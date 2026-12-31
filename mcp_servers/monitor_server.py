"""Prometheus-backed monitoring MCP server.

Unlike the original demo implementation, every returned data point comes from
Prometheus's HTTP API and includes the executed query and time range.
"""

from __future__ import annotations

import functools
import json
import logging
import math
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, get_args

import httpx
from fastmcp import FastMCP
from pydantic import Field

from app.config import config
from app.core.evidence import PROVENANCE_LABELS
from app.core.metric_series import (
    MAX_BYTES,
    MAX_INTERVALS,
    MAX_SERIES,
    mask_idle_error_rate,
    summarize_matrix,
)
from app.services.service_catalog import service_catalog
from mcp_servers.operations_health import register_operations_health

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("Monitor_MCP_Server")
mcp = FastMCP("Monitor")
register_operations_health(mcp, "monitor")

_SAFE_SERVICE = re.compile(r"^[A-Za-z0-9_.:-]+$")
ServiceMetric = Literal["cpu", "memory", "error_rate", "latency_p95", "up", "request_rate"]
LookbackMinutes = Annotated[int, Field(strict=True, ge=1, le=1440)]
_SUPPORTED_METRICS = set(get_args(ServiceMetric))


def log_tool_call(func: Callable[..., dict[str, Any]]):
    """Log tool calls without logging credentials or unbounded payloads."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        logger.info("Calling %s", func.__name__)
        try:
            result = func(*args, **kwargs)
            logger.info(
                "%s completed: success=%s points=%s",
                func.__name__,
                result.get("success"),
                len(result.get("data_points", [])),
            )
            return result
        except Exception:
            logger.exception("%s failed", func.__name__)
            raise

    return wrapper


def parse_time_or_default(time_str: str | None, default_offset_hours: int = 0) -> datetime:
    if time_str:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                return datetime.strptime(time_str, fmt).astimezone()
            except ValueError:
                continue
        try:
            return datetime.fromisoformat(time_str.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("time must be YYYY-MM-DD HH:MM:SS or ISO-8601") from exc
    return datetime.now().astimezone().replace(microsecond=0) + timedelta(
        hours=default_offset_hours
    )


def _step_seconds(interval: str) -> int:
    match = re.fullmatch(r"(\d+)([smh])", interval)
    if not match:
        raise ValueError("interval must use the form 30s, 1m, 5m, or 1h")
    value = int(match.group(1))
    if value < 1:
        raise ValueError("interval must be positive")
    unit = match.group(2)
    multiplier = {"s": 1, "m": 60, "h": 3600}[unit]
    return max(15, value * multiplier)


def _escape_label(value: str) -> str:
    if not _SAFE_SERVICE.fullmatch(value):
        raise ValueError("service_name contains unsupported characters")
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _metric_query(service_name: str, metric: str) -> tuple[str, str, str]:
    canonical_name, service = service_catalog.resolve_name(service_name)
    if canonical_name not in service_catalog.list_services():
        raise ValueError(
            "Unknown service; call list_monitored_services and use a registered service_name"
        )
    job = str(service.get("prometheus_job") or canonical_name)
    escaped_job = _escape_label(job)
    grouping = ", ".join(PROVENANCE_LABELS)
    total = f"sum by ({grouping})"
    request_rate = f'{total} (rate(oncall_http_requests_total{{job="{escaped_job}"}}[5m]))'
    failed_rate = (
        f'{total} (rate(oncall_http_requests_total{{job="{escaped_job}",status=~"5.."}}[5m]))'
    )
    configured = service.get("metrics", {}).get(metric)
    if configured:
        query = str(configured)
    else:
        defaults = {
            "cpu": f'{total} (oncall_process_cpu_percent{{job="{escaped_job}"}})',
            "memory": f'{total} (oncall_process_resident_memory_bytes{{job="{escaped_job}"}})',
            "error_rate": f"(({failed_rate} or (0 * {request_rate})) / {request_rate}) and ({request_rate} > 0)",
            "request_rate": request_rate,
            "latency_p95": (
                f"histogram_quantile(0.95, sum by (le, {grouping}) "
                f'(rate(oncall_http_request_duration_seconds_bucket{{job="{escaped_job}"}}[5m])))'
            ),
            "up": f'up{{job="{escaped_job}"}}',
        }
        query = defaults[metric]
    unit = {
        "cpu": "percent_of_one_cpu_core",
        "memory": "bytes",
        "error_rate": "ratio",
        "latency_p95": "seconds",
        "up": "boolean",
        "request_rate": "requests/second",
    }[metric]
    return canonical_name, query, unit


def _query_range(query: str, start: datetime, end: datetime, step: int) -> dict[str, Any]:
    """Read a bounded matrix, without inheriting ambient HTTP credentials or proxies."""
    url = f"{config.prometheus_base_url.rstrip('/')}/api/v1/query_range"
    deadline = config.prometheus_request_timeout
    params = {
        "query": query,
        "start": start.timestamp(),
        "end": end.timestamp(),
        "step": step,
        "limit": MAX_SERIES + 1,
        "timeout": f"{max(1, int(deadline * 1000))}ms",
    }
    with (
        httpx.Client(
            timeout=deadline,
            trust_env=False,
            follow_redirects=False,
            headers={"Accept-Encoding": "identity"},
        ) as client,
        client.stream("GET", url, params=params) as response,
    ):
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity") != "identity":
            raise ValueError("unexpected response encoding")
        raw = bytearray()
        for block in response.iter_bytes():
            if len(raw) + len(block) > MAX_BYTES:
                raise ValueError("response too large")
            raw.extend(block)
    return json.loads(raw)


def _query_service_metric(
    service_name: str,
    metric: str,
    start_time: str | None,
    end_time: str | None,
    interval: str,
    lookback_minutes: LookbackMinutes | None = None,
) -> dict[str, Any]:
    if metric not in _SUPPORTED_METRICS:
        raise ValueError(f"metric must be one of: {', '.join(sorted(_SUPPORTED_METRICS))}")
    canonical_name, query, unit = _metric_query(service_name, metric)
    step = _step_seconds(interval)
    if lookback_minutes is not None:
        if type(lookback_minutes) is not int or not 1 <= lookback_minutes <= 1440:
            raise ValueError("lookback_minutes must be an integer from 1 to 1440")
        if start_time is not None or end_time is not None:
            raise ValueError("lookback_minutes cannot be combined with start_time or end_time")
        end = datetime.now(UTC).replace(microsecond=0)
        start = end - timedelta(minutes=lookback_minutes)
    else:
        end = parse_time_or_default(end_time)
        start = parse_time_or_default(start_time) if start_time else end - timedelta(hours=1)
    result = {
        "source": "prometheus",
        "service_name": canonical_name,
        "metric": metric,
        "unit": unit,
        "promql": query,
        "time_range": {"start": start.isoformat(), "end": end.isoformat(), "step_seconds": step},
    }

    try:
        duration = end.timestamp() - start.timestamp()
        intervals = int(duration // step)
        if duration <= 0 or intervals > MAX_INTERVALS:
            raise ValueError("invalid query window")

        def read(key: str, expression: str) -> dict:
            payload = _query_range(expression, start, end, step)
            return summarize_matrix(key, payload, start.timestamp(), step, intervals)

        data = read(metric, query)
        traffic = {}
        traffic_query = None
        if metric == "error_rate" and data["status"] != "partial":
            _, traffic_query, _ = _metric_query(service_name, "request_rate")
            traffic = read("request_rate", traffic_query)
            mask_idle_error_rate(data, traffic)

        # Return only observed slots, with their original grid times. Metadata
        # makes a gap at the end distinguishable from a current zero.
        data_points = [
            {
                "timestamp": datetime.fromtimestamp(
                    start.timestamp() + index * step, UTC
                ).isoformat(),
                "value": value,
            }
            for index, value in enumerate(data.get("points", ()))
            if value is not None
        ]
        values = sorted(point["value"] for point in data_points)
        statistics = {}
        if values:
            statistics = {
                "avg": round(math.fsum(values) / len(values), 6),
                "min": min(values),
                "max": max(values),
                "p95": values[math.ceil(len(values) * 0.95) - 1],
            }
    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        ValueError,
        TypeError,
        OverflowError,
        OSError,
        RecursionError,
    ) as exc:
        # HTTP exceptions can include the entire URL, query or auth details.
        logger.warning("Metric request failed (%s)", type(exc).__name__)
        return {
            **result,
            "success": False,
            "data_status": "query_failed",
            "data_points": [],
            "error": "Prometheus 查询失败或采样数据无效，请检查时间窗、采样间隔和数据源。",
        }

    status = data["status"]
    messages = {
        "available": f"Prometheus 返回 {len(data_points)} 个完整采样点",
        "stale": "末次缺样，历史数据不能作为当前读数。",
        "partial": "目标缺样或响应不完整，无法确认当前读数。",
        "no_data": "没有有效样本，不能当作零。",
        "no_traffic": "末次请求速率为零，错误率不适用。",
    }
    return {
        **result,
        "success": True,
        **({"is_demo": True} if data.get("is_demo") else {}),
        "data_status": status,
        "data_points": data_points,
        "latest": data.get("latest"),
        "series": data.get("series"),
        "current_series": data.get("current_series"),
        "missing_slots": data.get("missing_slots"),
        "partial_slots": data.get("partial_slots"),
        "recent_change": data.get("recent_change"),
        "statistics": statistics,
        "request_rate_promql": traffic_query,
        "latest_request_rate": traffic.get("latest"),
        "message": ("演练数据，不能用来确认生产根因。" if data.get("is_demo") else "")
        + messages[status],
    }


@mcp.tool()
@log_tool_call
def query_service_metric(
    service_name: str,
    metric: ServiceMetric,
    start_time: str | None = None,
    end_time: str | None = None,
    interval: str = "1m",
    lookback_minutes: LookbackMinutes | None = None,
) -> dict[str, Any]:
    """Query a real Prometheus metric for a service.

    service_name must be a registered application from list_monitored_services;
    'all' is not a wildcard. Query each registered service separately.
    metric supports cpu, memory, error_rate, latency_p95, up, and request_rate.
    For the last N minutes, pass lookback_minutes=N (integer 1..1440) without
    start_time or end_time. The server computes the range from its UTC clock.
    Omit all three for the last hour. For historical queries use ISO-8601 times.
    request_rate uses the catalog PromQL and returns requests/second; an observed
    zero is available data, while absent series are no_data. The response includes
    the exact PromQL and time range used as diagnosis evidence. Use latest only
    when data_status is available. Stale and partial data are not current readings.
    """
    return _query_service_metric(
        service_name, metric, start_time, end_time, interval, lookback_minutes
    )


@mcp.tool()
@log_tool_call
def query_cpu_metrics(
    service_name: str,
    start_time: str | None = None,
    end_time: str | None = None,
    interval: str = "1m",
    lookback_minutes: LookbackMinutes | None = None,
) -> dict[str, Any]:
    """Query process CPU usage. For the last N minutes set lookback_minutes (1..1440)
    without start_time or end_time. Defaults to the last hour.
    """
    return _query_service_metric(
        service_name, "cpu", start_time, end_time, interval, lookback_minutes
    )


@mcp.tool()
@log_tool_call
def query_memory_metrics(
    service_name: str,
    start_time: str | None = None,
    end_time: str | None = None,
    interval: str = "1m",
    lookback_minutes: LookbackMinutes | None = None,
) -> dict[str, Any]:
    """Query resident memory bytes. For the last N minutes set lookback_minutes (1..1440)
    without start_time or end_time. Defaults to the last hour.
    """
    return _query_service_metric(
        service_name, "memory", start_time, end_time, interval, lookback_minutes
    )


if __name__ == "__main__":
    mcp.run(transport="streamable-http", host="127.0.0.1", port=8004, path="/mcp")
