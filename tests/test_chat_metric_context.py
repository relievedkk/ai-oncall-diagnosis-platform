"""Exercise the chat workflow without sending data to any provider."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from app.core.tool_data_boundary import ToolDataBoundaryMiddleware, compact_chat_metric
from app.services.conversation_memory import (
    ContextBudgetExceeded,
    SummaryMiddleware,
    TokenTrimMiddleware,
    payload_budget,
)
from app.services.rag_agent_service import (
    RagAgentService,
    checkpoint_manager,
    current_alert_heading,
)


def metric(i, **extra):
    payload = {
        "source": "prometheus",
        "service_name": "checkout" if i < 2 else "orders",
        "metric": "error_rate" if i % 2 else "latency_p95",
        "time_range": {"start": "2026-12-30T00:00Z", "end": "2026-12-30T01:00Z"},
        "data_points": [
            {"timestamp": f"2026-12-30T00:{n:02d}:00Z", "value": 0.123456789} for n in range(60)
        ],
        "data_status": "available",
        "success": True,
        "latest": 0.123456789,
        "statistics": {"avg": 0.123},
        "is_demo": True,
        **extra,
    }
    return ToolMessage(
        name="query_service_metric",
        tool_call_id=str(i),
        content=[{"type": "text", "text": json.dumps(payload)}],
        artifact="sensitive",
    )


@pytest.mark.asyncio
async def test_four_grids_fit_without_losing_evidence_or_resummarizing():
    messages = [
        HumanMessage(content="查告警和日志"),
        ToolMessage(content="x" * 2000, tool_call_id="l"),
    ]
    for i in range(4):
        messages.extend(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "query_service_metric", "id": str(i), "args": {}}],
                ),
                metric(i),
            ]
        )
    assert payload_budget(messages) > 16000
    update = TokenTrimMiddleware(16000).before_model({"messages": messages}, None)
    compact = update["messages"][1:]
    assert payload_budget(compact) < 16000
    assert len(compact) == len(messages)
    assert [m.tool_call_id for m in compact if isinstance(m, ToolMessage)][1:] == list("0123")
    assert all("data_points" not in str(m.content) for m in compact)
    compact.extend([AIMessage(content="有一个告警"), HumanMessage(content="有哪些关联日志？")])
    model = SimpleNamespace(ainvoke=AsyncMock())
    assert (
        await SummaryMiddleware(model, max_messages=5).abefore_model({"messages": compact}, None)
        is None
    )
    model.ainvoke.assert_not_called()
    with pytest.raises(ContextBudgetExceeded):
        TokenTrimMiddleware(500).before_model(
            {"messages": [HumanMessage(content="过长" * 100)]}, None
        )


@pytest.mark.asyncio
async def test_boundary_redacts_before_projecting_and_preserves_provenance():
    raw = metric(0, data_status="stale", password="hidden_example", missing_slots=1)
    result = await ToolDataBoundaryMiddleware().awrap_tool_call(None, AsyncMock(return_value=raw))
    data = json.loads(result.content[0]["text"])
    assert result.artifact is None and "hidden_example" not in str(result.content)
    assert data["latest"] is None and data["sample_count"] == 60
    assert data["missing_slots"] == 1 and data["data_status"] == "stale" and data["is_demo"]
    assert data["statistics"]["avg"] == 0.123 and "time_range" in data
    assert compact_chat_metric(result) is result
    assert "data_points" in raw.content[0]["text"]


@pytest.mark.parametrize("bad", [{"success": False}, {"truncated": True}, {"error": "timeout"}])
def test_bad_metric_is_not_reinterpreted(bad):
    raw = metric(1, **bad)
    assert compact_chat_metric(raw) is raw


def test_alert_heading_is_scoped_and_ignores_failed_scans_and_annotations():
    def scanned(**changes):
        data = {
            "success": True,
            "is_demo": True,
            "total": 2,
            "alerts": [
                {"alert_name": "HighP95", "state": "firing", "description": "secret"},
                {"alert_name": "[click](bad)", "state": "pending"},
            ],
            **changes,
        }
        return ToolMessage(
            content=json.dumps(data), tool_call_id="a", name="query_prometheus_alerts"
        )

    history = [HumanMessage(content="查询"), scanned(), metric(2), AIMessage(content="结果")]
    heading = current_alert_heading(history)
    assert "演练" in heading and "HighP95" in heading and "2 条" in heading
    assert "secret" not in heading and "click" not in heading
    assert "告警查询时间" not in heading
    observed = ToolDataBoundaryMiddleware().wrap_tool_call(None, lambda _: scanned())
    stamped = current_alert_heading([observed])
    assert "告警查询时间" in stamped
    restored = ToolMessage.model_validate_json(observed.model_dump_json())
    assert current_alert_heading([restored]) == stamped
    assert not current_alert_heading([*history, HumanMessage(content="继续")])
    for invalid in (
        scanned(success=False),
        scanned(total=0),
        scanned(truncated=True),
        scanned(data_status="partial"),
    ):
        assert not current_alert_heading([*history, invalid])


@pytest.mark.asyncio
async def test_history_and_stream_hide_tool_payloads_and_internal_summary(monkeypatch):
    recorded = [
        SystemMessage(content="internal"),
        HumanMessage(content="问题"),
        AIMessage(
            content="中间推断", tool_calls=[{"name": "query_service_metric", "args": {}, "id": "1"}]
        ),
        metric(1),
        AIMessage(content=[{"type": "text", "text": "回答"}]),
    ]
    record = SimpleNamespace(checkpoint={"channel_values": {"messages": recorded}})
    monkeypatch.setattr(
        checkpoint_manager,
        "initialize",
        AsyncMock(return_value=SimpleNamespace(aget_tuple=AsyncMock(return_value=record))),
    )

    async def stream(**kwargs):
        yield (
            AIMessageChunk(content="internal"),
            {"langgraph_node": "SummaryMiddleware.before_model"},
        )
        yield metric(1), {"langgraph_node": "tools"}
        yield AIMessageChunk(content="回答"), {"langgraph_node": "model"}

    service = object.__new__(RagAgentService)
    service._agent_initialized = True
    service.agent = SimpleNamespace(astream=stream)
    history = await service.get_session_history("test")
    assert [(row["role"], row["content"]) for row in history] == [
        ("user", "问题"),
        ("assistant", "回答"),
    ]
    events = [event async for event in service.query_stream("问题", "test")]
    assert [event["type"] for event in events] == ["tool_call", "content", "complete"]
    assert events[1]["data"] == "回答"
    assert "internal" not in str(events) and "data_points" not in str(events)
