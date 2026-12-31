"""Prometheus 告警查询工具

通过 Prometheus HTTP API `GET /api/v1/alerts` 拉取当前规则产生的告警列表
（含 pending / firing 等状态）。每条告警由「完整 labels」唯一标识，与 Prometheus
文档一致；不得仅用 `alertname` 去重，否则多实例同名规则会被错误合并。
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import httpx
from langchain_core.tools import tool
from loguru import logger

from app.config import config
from app.core.data_safety import bounded_tool_result
from app.core.evidence import is_demo_source

# Prometheus Alerts API 相对 base URL 的路径（与 Query API 的 /api/v1/query 并列）
ALERTS_API_PATH = "/api/v1/alerts"
MAX_ALERT_BYTES = 512 * 1024

# 常见 label：在简化输出中带出，便于扫一眼定位服务/实例/级别（不存在则省略）
COMMON_LABEL_KEYS = ("alertname", "severity", "instance", "job", "namespace", "pod")


def _parse_active_at(active_at_str: str) -> datetime | None:
    """将 Prometheus 返回的 activeAt（RFC3339 或带 Z 后缀）解析为 UTC 时间。"""
    if not active_at_str:
        return None
    try:
        s = active_at_str.replace("Z", "+00:00", 1)
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _labels_identity(labels: dict[str, Any]) -> str:
    """告警唯一键：完整 labels 的 JSON（键排序），用于去重或合并重复项。"""
    return json.dumps(labels, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def calculate_duration(active_at_str: str) -> str:
    """根据 activeAt 计算相对当前 UTC 的已持续时长（人类可读短文本）。"""
    active_at = _parse_active_at(active_at_str)
    if active_at is None:
        return "unknown"
    now = datetime.now(UTC)
    delta = now - active_at
    total_seconds = max(0, int(delta.total_seconds()))
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    seconds = total_seconds % 60
    if hours > 0:
        return f"{hours}h{minutes}m{seconds}s"
    if minutes > 0:
        return f"{minutes}m{seconds}s"
    return f"{seconds}s"


async def query_prometheus_alerts_api() -> tuple[dict[str, Any], str | None]:
    """Fetch a complete result. An incomplete scan must never be an all-clear."""
    url = config.prometheus_base_url.rstrip("/") + ALERTS_API_PATH
    deadline = config.prometheus_request_timeout
    try:
        async with (
            asyncio.timeout(deadline),
            httpx.AsyncClient(
                timeout=deadline,
                trust_env=False,
                follow_redirects=False,
                headers={"Accept-Encoding": "identity"},
            ) as client,
            client.stream("GET", url) as response,
        ):
            response.raise_for_status()
            if response.headers.get("content-encoding", "identity") != "identity":
                return {}, "unsupported Prometheus response encoding"
            raw = bytearray()
            async for block in response.aiter_bytes():
                if len(raw) + len(block) > MAX_ALERT_BYTES:
                    return {}, "Prometheus alert response exceeds the size limit"
                raw.extend(block)
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise ValueError("invalid response")
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, RecursionError) as exc:
        logger.warning("Prometheus alert read failed ({})", type(exc).__name__)
        return {}, "Prometheus 告警查询失败，请核对监控端点与数据格式。"
    return body, None


def _pick_common_labels(labels: dict[str, Any]) -> dict[str, Any]:
    """从 labels 中提取常用维度，减少 Agent 阅读整表 labels 的成本。"""
    out: dict[str, Any] = {}
    for k in COMMON_LABEL_KEYS:
        if k == "alertname":
            continue
        v = labels.get(k)
        if v is not None and v != "":
            out[k] = v
    return out


def _simplify_alerts(result: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Only explicit, well-formed lists can establish an empty scan."""
    data = result.get("data")
    if (
        result.get("warnings")
        or not isinstance(data, dict)
        or not isinstance(data.get("alerts"), list)
    ):
        raise ValueError("incomplete Prometheus alerts")
    unique: dict[str, dict] = {}
    for alert in data["alerts"]:
        if not isinstance(alert, dict):
            raise ValueError("invalid alert")
        labels = alert.get("labels")
        state = alert.get("state")
        annotations = alert.get("annotations", {})
        if (
            not isinstance(labels, dict)
            or not isinstance(labels.get("alertname"), str)
            or not labels["alertname"].strip()
            or not all(isinstance(value, str) for value in labels.values())
            or not isinstance(annotations, dict)
            or not all(isinstance(value, str) for value in annotations.values())
            or state not in ("firing", "pending")
        ):
            raise ValueError("malformed Prometheus alert")
        identity = _labels_identity(labels)
        previous = unique.get(identity)
        # Deduplicate replicas by complete labels, independent of response order.
        # A firing alert takes priority over a pending replica.
        if previous is not None and _priority(previous) >= _priority(alert):
            continue
        unique[identity] = alert

    simplified = []
    state_counts: dict[str, int] = {}
    for alert in unique.values():
        labels = alert["labels"]
        annotations = alert.get("annotations", {})
        state = alert["state"]
        state_counts[state] = state_counts.get(state, 0) + 1
        active_at = str(alert.get("activeAt", "") or "")
        simplified.append(
            {
                "alert_name": labels["alertname"],
                "labels": labels,
                "common_labels": _pick_common_labels(labels),
                "description": annotations.get("description", ""),
                "summary": annotations.get("summary", ""),
                "state": state,
                "active_at": active_at,
                "duration": calculate_duration(active_at),
            }
        )
    simplified.sort(
        key=lambda row: _parse_active_at(row["active_at"]) or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    return simplified, state_counts


def _priority(alert: dict) -> tuple[bool, datetime]:
    since = _parse_active_at(str(alert.get("activeAt", "")))
    return alert["state"] == "firing", since or datetime.min.replace(tzinfo=UTC)


def _alert_response(result: dict[str, Any], err: str | None = None) -> str:
    if err or not isinstance(result, dict) or result.get("status") != "success":
        return json.dumps(
            {"success": False, "error": err or "Prometheus 未返回成功状态。"}, ensure_ascii=False
        )
    try:
        simplified, counts = _simplify_alerts(result)
    except (ValueError, OverflowError, RecursionError):
        return json.dumps(
            {
                "success": False,
                "error": "告警列表格式异常或存在上游警告，无法确认当前告警数量。",
            },
            ensure_ascii=False,
        )
    total = len(simplified)
    data = result["data"]
    demo = (
        is_demo_source(result)
        or is_demo_source(data)
        or any(is_demo_source(alert) or is_demo_source(alert["labels"]) for alert in data["alerts"])
    )
    logger.info("Prometheus alerts query completed: {} alerts, states={}", total, counts)
    out = {
        "success": True,
        **({"is_demo": True} if demo else {}),
        "alerts": simplified,
        "state_counts": counts,
        "total": total,
        "message": ("演练数据。" if demo else "")
        + f"已获取 {total} 条告警（按 activeAt 从新到旧），状态分布: {counts}",
    }
    safe = bounded_tool_result(out)
    if safe.get("truncated"):
        # A complete upstream scan can still be too large for the model's
        # result budget. Preserve counts without emitting a broken JSON preview.
        safe = {
            "success": False,
            "truncated": True,
            "data_status": "partial",
            "error": "tool_result_truncated",
            "is_demo": demo,
            "total": total,
            "state_counts": counts,
            "message": ("演练数据。" if demo else "")
            + "告警明细超过工具上限，仅返回去重统计，不能据此确认根因。",
        }
    return json.dumps(safe, ensure_ascii=False)


@tool
async def query_prometheus_alerts() -> str:
    """查询 Prometheus 服务端当前活动告警（HTTP GET /api/v1/alerts）。

    适用场景：用户关心「有没有告警」「哪些规则在 firing/pending」「最近触发了什么告警」
    「排查监控告警」「和 Prometheus 告警规则相关的现状」等运维/可观测性问题；无需用户
    提供参数，直接调用即可拉取服务端已聚合的告警列表。

    行为说明：向配置项 `prometheus_base_url` 指向的 Prometheus 拉取告警；结果按激活时间
    从新到旧排序；每条包含 alert 名称、labels、常见维度摘要、描述/摘要注解、状态与
    持续时长等。返回 JSON 字符串，含 success、alerts、state_counts 等字段。

    注意：这是 Prometheus 内置告警 API，不是执行 PromQL 指标查询，也不是 Alertmanager
    的通知/静默接口；若需查指标曲线请用 MCP 或其它指标工具。

    Returns:
        str: JSON 字符串。成功时含告警列表与状态统计；失败时含 success=false 与 error。
    """
    return _alert_response(*await query_prometheus_alerts_api())
