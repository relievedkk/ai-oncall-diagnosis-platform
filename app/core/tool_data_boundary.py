"""Keep chat evidence useful without replaying entire time series on every turn."""

import json
from datetime import UTC, datetime

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import ToolMessage

from app.core.data_safety import sanitize_tool_message

_METRIC_TOOLS = {"query_service_metric", "query_cpu_metrics", "query_memory_metrics"}


def compact_chat_metric(message):
    """Project a sanitized monitor result, never promote errors or incomplete previews."""
    if (
        not isinstance(message, ToolMessage)
        or message.name not in _METRIC_TOOLS
        or message.status != "success"
    ):
        return message
    content = message.content
    block = None
    if isinstance(content, list) and len(content) == 1:
        block = content[0]
        if not isinstance(block, dict) or block.get("type") != "text" or block.get("isError"):
            return message
        content = block.get("text")
    if not isinstance(content, str):
        return message
    try:
        data = json.loads(content)
    except (ValueError, RecursionError):
        return message
    if (
        not isinstance(data, dict)
        or data.get("source") != "prometheus"
        or data.get("success") is not True
        or data.get("truncated")
        or data.get("error")
        or not isinstance(data.get("data_points"), list)
        or not data.get("data_status")
        or not data.get("time_range")
    ):
        return message
    # Preserve the monitor's statistics, units, source flags, gaps and exact query.
    # A historical point must never become the current value for stale data.
    points = data.pop("data_points")
    data["sample_count"] = len(points)
    if data["data_status"] != "available":
        data["latest"] = None
    try:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (ValueError, RecursionError):
        return message
    projected = [{**block, "text": text}] if block is not None else text
    return message.model_copy(update={"content": projected, "artifact": None})


def prepare_chat_result(message):
    safe = compact_chat_metric(sanitize_tool_message(message))
    if isinstance(safe, ToolMessage) and safe.name == "query_prometheus_alerts":
        # Persist the retrieval time with the result. A history view must not
        # substitute its own rendering time for the original tool call.
        metadata = {**safe.response_metadata, "oncall_observed_at": datetime.now(UTC).isoformat()}
        return safe.model_copy(update={"response_metadata": metadata})
    return safe


class ToolDataBoundaryMiddleware(AgentMiddleware):
    async def awrap_tool_call(self, request, handler):
        return prepare_chat_result(await handler(request))

    def wrap_tool_call(self, request, handler):
        return prepare_chat_result(handler(request))
