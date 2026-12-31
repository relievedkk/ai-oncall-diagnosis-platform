"""Bounded, read-only collection for the interactive active-alert scan."""

import asyncio
import json
import re
import time
from datetime import datetime
from uuid import uuid4

from langchain_core.messages import ToolMessage

from app.core.evidence import decode_evidence_result, evidence_response_layers

from .query_policy import MAX_BATCH_SIZE

MANUAL_PLAN = (
    "获取 Prometheus 活跃告警",
    "核对告警服务及已登记直接依赖近 15 分钟的指标和错误日志",
)
MANUAL_TASK = (
    "依据本次扫描的原始观测生成一份简短的结构化告警诊断。"
    "按服务说明告警、近 15 分钟指标、错误日志和上下游关联。区分已证实的观测、"
    "待验证的假设和缺失证据，列出优先核查的具体事项。"
    "演练数据只可作为待复核线索，不能证明生产根因。不能从空日志推断恢复。"
    "response 仅填一句摘要，不重复撰写报告，不提出自动处置。"
)


def _call(name, **args):
    return {"id": str(uuid4()), "name": name, "args": args}


def read_timeout():
    from app.config import config

    # The error-rate tool can require two sequential Prometheus reads.
    return min(30.0, max(1.0, config.prometheus_request_timeout * 2 + 1))


def _matches_query(content, args, started_at):
    layers = evidence_response_layers(content)
    if not layers:
        return False
    for layer in layers:
        if any(
            key in layer and layer[key] != args[key]
            for key in ("service_name", "metric")
            if key in args
        ):
            return False
    response = layers[-1]
    if response.get("success") is not True:
        return False
    duration = args["lookback_minutes"] * 60
    try:
        if "metric" in args and "time_range" in response:
            window = response["time_range"]
            start, end = (
                datetime.fromisoformat(window[key]).timestamp() for key in ("start", "end")
            )
        elif "metric" not in args and "query" in response:
            query = response["query"]
            start, end = query["From"] / 1000, query["To"] / 1000
        else:
            # Older tools may not include the resolved time range.
            return True
    except (KeyError, ValueError, TypeError, OverflowError, OSError):
        return False
    # Allow modest worker/provider clock skew, never a stale or wider query.
    return abs(end - start - duration) < 1 and started_at - 60 <= end <= time.time() + 60


async def checked_read(request, execute):
    """A slow or mismatched response must not discard successful sibling reads."""
    call = request.tool_call
    started_at = time.time()
    try:
        async with asyncio.timeout(read_timeout()):
            reply = await execute(request)
        if reply.status == "error":
            return reply
        layers = evidence_response_layers(reply.content)
        if layers and layers[-1].get("success") is False:
            return reply  # Preserve retryability and upstream failure details.
        if _matches_query(reply.content, call["args"], started_at):
            return reply
        reason = "工具响应无效，或服务、指标、时间窗与请求不符。"
    except TimeoutError:
        reason = "工具查询超时。"
    return ToolMessage(
        name=call["name"],
        tool_call_id=call["id"],
        status="error",
        content=json.dumps({"success": False, "error": reason}, ensure_ascii=False),
    )


def _alert_metric(alert):
    # Use rule identifiers only. Descriptions and free-form annotations never route reads.
    labels = alert["labels"]
    metric = labels.get("metric")
    if metric in {"cpu", "memory", "up", "latency_p95", "error_rate", "request_rate"}:
        return metric
    rule = re.sub(
        r"[-_. :]", "", str(alert.get("alert_name") or labels.get("alertname", "")).casefold()
    )
    if rule == "up" or any(
        key in rule
        for key in ("down", "unavailable", "unreachable", "healthcheck", "存活", "离线", "不可用")
    ):
        return "up"
    for kind, keys in (
        ("cpu", ("cpu", "处理器")),
        ("memory", ("memory", "memusage", "oom", "内存")),
        ("error_rate", ("error", "5xx", "failure", "错误率", "失败率")),
        ("latency_p95", ("p95", "latency", "timeout", "延迟", "超时")),
        (
            "request_rate",
            (
                "requestrate",
                "requestspersecond",
                "qps",
                "rps",
                "traffic",
                "请求量",
                "请求速率",
                "流量",
            ),
        ),
    ):
        if any(key in rule for key in keys):
            return kind
    return None


def _reads_for(names, entries, priorities):
    metrics = {}
    for name in names:
        configured = entries[name].get("metrics", {})
        preferred = priorities.get(name, [])
        # The monitor has built-in expressions for all standard metrics, including up.
        fallback = next(
            (
                key
                for key in ("latency_p95", "error_rate", "cpu", "memory", "request_rate")
                if key in configured
            ),
            "up",
        )
        metrics[name] = list(preferred) or [fallback]
        if not configured and "up" not in metrics[name]:
            metrics[name].append("up")
        if "error_rate" in configured and "error_rate" not in metrics[name]:
            metrics[name].append("error_rate")
    for name, keys in metrics.items():
        yield _call("query_service_metric", service_name=name, metric=keys[0], lookback_minutes=15)
    for name in names:
        if entries[name].get("cls", {}).get("topic_id"):
            yield _call("query_service_logs", service_name=name, lookback_minutes=15, limit=20)
    for name, keys in metrics.items():
        for key in keys[1:]:
            yield _call("query_service_metric", service_name=name, metric=key, lookback_minutes=15)


def manual_excerpts(evidence):
    """Keep refs, source flags, timestamps and aggregates. Validate only against originals."""
    excerpts = []
    for row in evidence:
        payload = decode_evidence_result(row)
        if payload is None:
            excerpts.append(row)
            continue
        if row.get("source") == "query_service_metric":
            for key in ("promql", "request_rate_promql"):
                payload.pop(key, None)
            if payload.get("statistics") and isinstance(payload.get("data_points"), list):
                points = payload.pop("data_points")
                payload["sample_count"] = len(points)
                if points:
                    payload["last_sample"] = points[-1]
        elif row.get("source") == "query_service_logs":
            query = payload.pop("query", None)
            if isinstance(query, dict):
                payload["time_window_ms"] = [query.get("From"), query.get("To")]
        excerpts.append({**row, "result": payload})
    return excerpts


def manual_reads(state, scope, catalog):
    """Use only the current alert labels and trusted catalog edges for routing."""
    if state["plan"][0] == MANUAL_PLAN[0]:
        return [_call("query_prometheus_alerts")], "已查询当前活跃告警。"
    scan = next(
        (
            item
            for item in reversed(state["evidence"])
            if item.get("source") == "query_prometheus_alerts"
        ),
        {},
    )
    layers = evidence_response_layers(scan)
    if not layers or scan.get("task_scope") != scope or scan.get("success") is not True:
        raise ValueError("Missing current alert scan")
    payload = layers[-1]
    alerts = payload.get("alerts")
    if (
        payload.get("success") is not True
        or not isinstance(alerts, list)
        or payload.get("truncated")
    ):
        raise ValueError("Incomplete alert scan")

    entries = catalog.list_services()
    targets = {}
    unmatched = 0
    for alert in alerts:
        labels = alert["labels"]
        if not isinstance(labels, dict) or not any(
            labels.get(key) for key in ("service", "job", "app", "instance")
        ):
            unmatched += 1
            continue
        # Unknown explicit services must never fall through to a shared exporter job.
        name, _ = catalog.resolve(
            {"service": labels["service"]} if labels.get("service") else labels
        )
        if name in entries:
            requested = targets.setdefault(name, [])
            metric = _alert_metric(alert)
            if metric and metric not in requested:
                requested.append(metric)
        else:
            unmatched += 1
    # Never follow a destination suggested by arbitrary log or annotation text.
    services = dict(targets)
    for target in targets:
        for dep in entries[target].get("depends_on", ()):
            if dep in entries:
                services[dep] = None

    if not targets:
        if alerts:
            return [], f"共 {len(alerts)} 条告警，均未匹配服务目录，未查询指标或日志。"
        return [], "未获得可核查的告警服务，当前数据来源无法证明无活跃告警。"
    dependencies = [name for name in services if name not in targets]
    calls = [*_reads_for(targets, entries, targets), *_reads_for(dependencies, entries, {})]
    batch = calls[:MAX_BATCH_SIZE]
    queried = list(dict.fromkeys(c["args"]["service_name"] for c in batch))
    message = f"近 15 分钟核查了 {len(queried)} 个服务（{'、'.join(queried) or '无匹配服务'}），共 {len(batch)} 项查询。"
    if unmatched or len(queried) < len(services) or len(calls) > len(batch):
        message += (
            f"有 {unmatched} 条告警未匹配目录，{len(services) - len(queried)} 个服务未覆盖，"
            f"{len(calls) - len(batch)} 项查询因批次上限未执行。"
        )
    return batch, message
