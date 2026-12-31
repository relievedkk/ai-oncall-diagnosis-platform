"""Bound the fan-out of model requests before dispatching any part of a batch."""

import json
import re
from datetime import datetime

from app.core.metric_series import MAX_INTERVALS

MAX_BATCH_SIZE = 8
MAX_TASK_ATTEMPTS = 32
MAX_QUERY_POINTS = MAX_INTERVALS + 1
_METRIC_ALIASES = {"query_cpu_metrics": "cpu", "query_memory_metrics": "memory"}
_SERVICE_READS = {
    "query_service_metric",
    "query_service_metrics",
    "query_service_logs",
    *_METRIC_ALIASES,
}
READ_TOOLS = frozenset(
    {*_SERVICE_READS, "query_prometheus_alerts", "retrieve_knowledge", "list_monitored_services"}
)


class QueryRejected(ValueError):
    """Public reason codes only. Never echo model arguments in diagnostics."""


def _validate_metric_window(args: dict) -> None:
    match = re.fullmatch(r"([1-9]\d{0,6})([smh])", str(args.get("interval", "1m")))
    if not match:
        raise QueryRejected("invalid_metric_interval")
    step = max(15, int(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]])
    now = datetime.now().astimezone().timestamp()

    def timestamp(key, default):
        value = args.get(key)
        if value is None:
            return default
        if not isinstance(value, str):
            raise QueryRejected("invalid_metric_window")
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError, OSError):
            raise QueryRejected("invalid_metric_window") from None

    minutes = args.get("lookback_minutes")
    if minutes is not None:
        if (
            type(minutes) is not int
            or not 1 <= minutes <= 1440
            or any(args.get(key) is not None for key in ("start_time", "end_time"))
        ):
            raise QueryRejected("invalid_metric_window")
        duration = minutes * 60
    else:
        end = timestamp("end_time", now)
        duration = end - timestamp("start_time", end - 3600)
    if duration <= 0 or duration // step + 1 > MAX_QUERY_POINTS:
        raise QueryRejected("invalid_metric_window")


def _key(call, target_service: str, production: bool) -> str:
    name = call["name"]
    args = dict(call["args"])
    if production and name in _SERVICE_READS:
        service = args.get("service_name")
        if (
            not isinstance(service, str)
            or not service.strip()
            or service.casefold() in {"all", "*"}
        ):
            raise QueryRejected("invalid_query_target")
        if target_service and service != target_service:
            raise QueryRejected("query_target_mismatch")
    if production and name == "query_service_logs":
        if args.keys() - {"service_name", "lookback_minutes", "limit"}:
            raise QueryRejected("invalid_log_window")
        for key, default, maximum in (("lookback_minutes", 15, 1440), ("limit", 20, 100)):
            value = args.setdefault(key, default)
            if type(value) is not int or not 1 <= value <= maximum:
                raise QueryRejected("invalid_log_window")
    if production and (name == "query_service_metric" or name in _METRIC_ALIASES):
        if name in _METRIC_ALIASES:
            args["metric"] = _METRIC_ALIASES[name]
            name = "query_service_metric"
        if args.get("metric") not in (
            "cpu",
            "memory",
            "error_rate",
            "request_rate",
            "latency_p95",
            "up",
        ):
            raise QueryRejected("invalid_metric")
        _validate_metric_window(args)
        args.setdefault("interval", "1m")
        for key in ("start_time", "end_time", "lookback_minutes"):
            if args.get(key) is None:
                args.pop(key, None)
    try:
        return json.dumps([name, args], sort_keys=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise QueryRejected("invalid_query_arguments") from None


def prepare_batch(calls, *, target_service, production, seen, remaining):
    """Return unique calls, their keys, and IDs to acknowledge without new observations."""
    if len(calls) > MAX_BATCH_SIZE:
        raise QueryRejected("tool_batch_limit")
    keys, pending, duplicates = {}, [], {}
    first_ids = dict(seen)
    for call in calls:
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id.strip() or call_id in keys:
            raise QueryRejected("invalid_tool_call_id")
        key = _key(call, target_service, production)
        keys[call_id] = key
        if call["name"] in READ_TOOLS:
            if key in first_ids:
                duplicates[call_id] = first_ids[key]
                continue
            first_ids[key] = call_id
        pending.append(call)
    if len(pending) > remaining:
        raise QueryRejected("tool_attempt_limit")
    return pending, keys, duplicates
