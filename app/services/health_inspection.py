"""Evidence-bounded, read-only inspection of registered application services."""

import asyncio
import json
import math
import re
from datetime import datetime, timedelta
from typing import Any

from app.agent.mcp_client import get_mcp_client_with_retry
from app.config import config
from app.core.data_safety import redact_sensitive
from app.core.evidence import is_demo_source
from app.services.service_catalog import service_catalog
from app.tools.service_observability import query_service_logs

METRICS = {
    "up": "存活状态",
    "cpu": "CPU",
    "memory": "内存",
    "latency_p95": "P95 延迟",
    "error_rate": "错误率",
}


def is_full_health_request(question: str) -> bool:
    """Recognize explicit requests for the complete registered-service checklist."""
    normalized = re.sub(r"\s+", "", question).lower()
    return bool(
        re.match(r"^(?:请帮我|帮我|请)?(?:主动检查|主动巡检|检查)(?:所有|全部)服务", normalized)
        and all(word in normalized for word in ("存活", "cpu", "内存", "延迟", "错误率", "日志"))
    )


def _decode_metric(blocks: Any) -> dict[str, Any]:
    if isinstance(blocks, dict) and "success" in blocks:
        return blocks
    if isinstance(blocks, list) and len(blocks) == 1:
        block = blocks[0]
        if isinstance(block, dict) and block.get("type") == "text":
            payload = json.loads(block["text"])
            if isinstance(payload, dict) and "success" in payload and not block.get("isError"):
                if is_demo_source(block):
                    payload["is_demo"] = True
                return payload
    raise ValueError("Monitor returned no readable metric response")


def _cell(value: Any) -> str:
    """Keep error and source data from breaking the Markdown table structure."""
    return (
        str(redact_sensitive(str(value)))[:512]
        .replace("|", "\\|")
        .replace("\n", " ")
        .replace("\r", " ")
        .replace("`", "′")
    )


def _finite(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _metric_summary(metric: str, evidence: dict[str, Any]) -> str:
    if evidence.get("success") is not True or evidence.get("error") or evidence.get("isError"):
        return "查询失败：" + _cell(evidence.get("error", "未知错误"))
    if evidence.get("data_status") == "stale":
        return "末次缺样，历史样本不能代表当前状态"
    if evidence.get("data_status") == "partial":
        return "数据不完整，请核对采集目标与指标查询"
    if metric == "error_rate" and evidence.get("data_status") == "no_traffic":
        return "最新请求速率为 0，当前无流量；错误率不适用（不能当作 0）"
    if evidence.get("data_status") not in (None, "available", "no_data") or evidence.get(
        "truncated"
    ):
        return "指标状态异常，不能判断当前状态"
    points = evidence.get("data_points", [])
    if not isinstance(points, list) or not points or evidence.get("data_status") == "no_data":
        return (
            "缺少有效数据；不能判断错误率为 0"
            if metric == "error_rate"
            else "缺少有效数据；不能判断健康状态"
        )
    latest = points[-1].get("value") if isinstance(points[-1], dict) else None
    if (
        not _finite(latest)
        or latest < 0
        or (metric == "error_rate" and latest > 1)
        or (
            "latest" in evidence
            and (not _finite(evidence["latest"]) or evidence["latest"] != latest)
        )
    ):
        return "采样值异常，不能判断当前状态"
    unit = {
        "percent_of_one_cpu_core": "%（单核）",
        "bytes": "bytes",
        "seconds": "秒",
        "ratio": "（比例）",
    }.get(str(evidence.get("unit")), "")
    if metric == "up":
        count = evidence.get("current_series")
        if type(count) is int and count > 1:
            if latest == 0:
                return f"{count} 个采集目标中至少一个抓取失败，需逐个核对"
            if latest == 1:
                return f"{count} 个采集目标当前均可达（不代表窗口内始终在线）"
        state = "在线" if latest == 1 else "抓取失败/不在线" if latest == 0 else "状态未知"
        return f"{state}；最近采样 up={_cell(latest)}（不代表窗口内始终在线）"
    summary = f"最近采样 {_cell(latest)} {unit}"
    stats = evidence.get("statistics")
    maximum = stats.get("max") if isinstance(stats, dict) else None
    if _finite(maximum) and maximum >= latest:
        summary += f"；窗口最大 {_cell(maximum)} {unit}"
    change = evidence.get("recent_change")
    if (
        isinstance(change, dict)
        and _finite(change.get("change_percent"))
        and type(change.get("baseline_points")) is int
        and 12 <= change["baseline_points"] <= 24
    ):
        summary += f"；近 3 点中位数较此前 {_cell(change.get('baseline_points'))} 点变化 {change['change_percent']:+.2f}%"
    if evidence.get("missing_slots") or evidence.get("partial_slots"):
        summary += "；窗口内有缺样"
    return summary


async def inspect_registered_services() -> str:
    """Collect all six checks and render findings without model reinterpretation."""
    services = service_catalog.list_services()
    end = datetime.now().astimezone().replace(microsecond=0)
    start = end - timedelta(minutes=15)
    lines = [
        "# 主动健康检查报告",
        "",
        "检查范围：已登记应用服务 "
        + ("、".join(services) or "（无）")
        + "；不包含未登记应用及基础设施。",
        f"查询时间窗口：{start.isoformat()} 至 {end.isoformat()}（最近 15 分钟）。",
        "",
    ]
    if not services:
        return "\n".join(lines + ["服务目录为空，未执行检查。"])
    metric_tool = None
    monitor_error = ""
    # The error ratio also fetches traffic. Bound stalled MCP calls independently
    # so that successful checks can still be shown alongside a failed one.
    deadline = min(30.0, max(1.0, config.prometheus_request_timeout * 2 + 1))
    try:
        async with asyncio.timeout(deadline):
            client = await get_mcp_client_with_retry()
            tools = await client.get_tools(server_name="monitor")
        metric_tool = next(tool for tool in tools if tool.name == "query_service_metric")
    except Exception as exc:
        monitor_error = f"无法连接监控工具（{type(exc).__name__}）"

    async def metric_query(name: str, metric: str) -> dict[str, Any]:
        if metric_tool is None:
            return {"success": False, "error": monitor_error}
        try:
            async with asyncio.timeout(deadline):
                blocks = await metric_tool.ainvoke(
                    {
                        "service_name": name,
                        "metric": metric,
                        "start_time": start.isoformat(),
                        "end_time": end.isoformat(),
                        "interval": "1m",
                    }
                )
            return _decode_metric(blocks)
        except Exception as exc:
            return {"success": False, "error": f"指标请求失败（{type(exc).__name__}）"}

    async def log_query(name: str) -> dict[str, Any]:
        try:
            async with asyncio.timeout(deadline):
                result = await query_service_logs.ainvoke(
                    {"service_name": name, "lookback_minutes": 15}
                )
            if not isinstance(result, dict):
                raise ValueError("invalid log envelope")
            return result
        except Exception as exc:
            return {"success": False, "error": f"日志请求失败（{type(exc).__name__}）"}

    # Bound fan-out per service to its five metrics and one log query.
    for name in services:
        results = await asyncio.gather(
            *(metric_query(name, metric) for metric in METRICS), log_query(name)
        )
        lines += [f"## {_cell(name)}", "", "| 检查项 | 实际结果 |", "| --- | --- |"]
        for (metric, label), result in zip(METRICS.items(), results[:-1], strict=True):
            origin = "（演练数据）" if is_demo_source(result) else ""
            lines.append(f"| {label} | {origin}{_metric_summary(metric, result)} |")
        logs = results[-1]
        count = logs.get("returned_count")
        if logs.get("success") is True and type(count) is int and count >= 0:
            log_text = f"返回 {logs['returned_count']} 条匹配记录"
            if is_demo_source(logs):
                log_text += "（演练数据）"
            if logs.get("pattern_count") and logs.get("largest_pattern"):
                log_text += f"；相似消息分为 {logs['pattern_count']} 组，最大一组 {logs['largest_pattern']} 条"
            if logs.get("possibly_truncated"):
                log_text += "；本页可能被截断"
        else:
            log_text = "查询失败：" + _cell(logs.get("error", "未知错误"))
        lines += [
            f"| 近期异常日志 | {log_text} |",
            "",
            "指标来源：Prometheus `query_service_metric`。",
        ]
        if any(is_demo_source(result) for result in results[:-1]):
            lines.append("指标含演练数据，不能据此确认生产根因。")
        for (_metric, label), result in zip(METRICS.items(), results[:-1], strict=True):
            if result.get("promql"):
                lines.append(f"- {label} PromQL：`{_cell(result['promql'])}`")
        if is_demo_source(logs):
            lines.append("日志来源：演练数据，不能据此确认生产根因。")
        elif (
            isinstance(logs.get("query"), dict)
            and {"Region", "TopicId", "Query"} <= logs["query"].keys()
        ):
            query = logs["query"]
            lines.append(
                f"日志来源：CLS SearchLog；地域 `{_cell(query['Region'])}`，主题 `{_cell(query['TopicId'])}`，查询 `{_cell(query['Query'])}`。"
            )
        lines.append("")
    lines += [
        "证据边界：指标缺失或查询失败时不能判定健康；未配置判定阈值，因此不生成‘整体正常’结论。",
        "日志按相似消息分组，组数不代表故障数。未验证采集完整性，零条匹配不能据此判断应用没有异常。",
    ]
    return "\n".join(lines)
