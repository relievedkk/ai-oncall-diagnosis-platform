"""Production graph safeguards, exercised with isolated read tools and scripted models."""

import json

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import MemorySaver

from app.agent.aiops.query_policy import MAX_TASK_ATTEMPTS
from app.agent.aiops.replanner import (
    _find_empty_alert_scan,
    _generate_response_and_close_plan,
    _partial_result,
    replanner,
)
from app.agent.aiops.runtime import DiagnosisRuntime, diagnosis_runtime
from app.core.diagnosis_result import normalize_result, render_result
from app.models.alerts import AlertmanagerAlert
from app.services.aiops_service import AIOpsService
from app.services.diagnosis_runner import build_alert_task
from app.tools.service_observability import query_service_logs
from tests.test_diagnosis_completeness import typed_claim
from tests.test_diagnosis_result import OTHER, REF, metric
from tests.test_evidence_capture import ToolModel, setup_executor
from tests.test_structured_diagnosis_pipeline import Model


def reading(value=99, stamp=1, **extra):
    return {
        "success": True,
        "metric": "cpu",
        "service_name": "checkout",
        "data_points": [{"timestamp": stamp, "value": value}],
        **extra,
    }


def normalize(evidence, raw=None):
    return normalize_result(
        raw or typed_claim(),
        evidence,
        task_scope="task-a",
        target_service="checkout",
        require_complete=True,
        termination_reason="sufficient_evidence",
    )


@pytest.mark.parametrize(
    "change",
    [
        {"result": reading(metric="memory")},
        {"result": reading(provenance={"kind": "Synthetic_Fixture"})},
        {"result": reading(truncated=True)},
        {"result": reading(data_points=[{"timestamp": 1, "value": 95, "is_demo": True}])},
        {"result": reading(data_points=[])},
        {
            "service_name": "",
            "query": {"service_name": "checkout"},
            "result": reading(service_name=""),
        },
        {
            "result": {"success": True, "alerts": [{"labels": {"service": "checkout"}}]},
            "evidence_type": "alert",
        },
        {
            "evidence_type": "log",
            "result": {
                "success": True,
                "records": [{"LogJson": json.dumps({"service": "billing", "message": "error"})}],
            },
        },
    ],
)
def test_unsupported_claim_has_no_verdict_and_has_followup(change):
    result = normalize([metric(**change)])
    assert result["outcome"] == "insufficient_evidence"
    assert result["root_cause_service"] == ""
    assert result["fault_type"] == "unknown"
    assert result["summary"] != typed_claim()["summary"]
    assert result["termination_reason"] == "incomplete_diagnosis"
    assert result["validation_issues"] and result["next_checks"]
    assert result["hypotheses"][0]["status"] == "unverified"


def test_contradictory_readings_detected_even_if_model_ignores_second_ref():
    first = metric(result=reading(stamp="2026-01-01T00:00:00Z"))
    second = metric(evidence_ref=OTHER, result=reading(42, "2026-01-01T08:00:00+08:00"))
    report = normalize([first, second])
    assert report["outcome"] == "insufficient_evidence"
    assert set(report["observations"][0]["evidence_refs"]) == {OTHER, REF}
    assert OTHER in render_result(report).replace("\\-", "-")
    second["result"] = reading(42, "2026-01-01T08:01:00+08:00")
    assert normalize([first, second])["diagnosis_complete"]


@pytest.mark.parametrize(
    "defect", ["overlap", "opposing", "competing", "unrelated", "foreign", "instance"]
)
def test_competing_or_unrelated_claims_preserve_evidence_but_block_diagnosis(defect):
    raw = typed_claim()
    row = raw["hypotheses"][0]
    second = metric(evidence_ref=OTHER, result=reading(42, stamp=2, instance="node-2"))
    if defect == "overlap":
        row["opposing_refs"] = [REF]
    elif defect == "opposing":
        row["opposing_refs"] = [OTHER]
    elif defect == "competing":
        raw["candidate_comparisons"] = [{**row, "fault_type": "mem"}]
    elif defect == "unrelated":
        raw["cause_evidence_refs"] = [OTHER]
        second["result"].pop("instance")
    elif defect == "foreign":
        raw["root_cause_service"] = row["service"] = "billing"
    else:
        row["supporting_refs"].append(OTHER)
    result = normalize([metric(result=reading(instance="node-1")), second], raw)
    assert result["outcome"] == "insufficient_evidence"
    assert result["hypotheses"][0]["opposing_refs"] == row["opposing_refs"]
    assert result["next_checks"] and result["validation_issues"]


@pytest.mark.parametrize(
    "change",
    [
        {"total": False},
        {"state_counts": {"firing": 1}},
        {"source": "demo"},
        {"truncated": True},
        {"state_counts": []},
    ],
)
def test_invalid_empty_scan_never_ends_task(change):
    item = {
        "source": "query_prometheus_alerts",
        "task_scope": "task-a",
        "result": {"alerts": [], "success": True, "total": 0, **change},
    }
    assert _find_empty_alert_scan([item], task_scope="task-a") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variation", ["valid", "other_service", "legacy", "conflict", "insufficient"]
)
async def test_only_complete_same_service_report_can_submit_proposal(variation):
    proposal = {
        "service_name": "billing" if variation == "other_service" else "checkout",
        "action_type": "scale_out",
        "replicas_delta": 1,
        "reason": "capacity",
    }
    claim = typed_claim()
    if variation == "insufficient":
        claim["outcome"] = "insufficient_evidence"
    if variation == "conflict":
        claim["hypotheses"][0]["opposing_refs"] = [REF]
    model = Model(
        {
            "response": "confirmed",
            "diagnosis_result": None if variation == "legacy" else claim,
            "remediation": proposal,
        }
    )
    state = {
        "task_scope": "task-a",
        "target_service": "checkout",
        "evidence": [metric(result=reading())],
    }
    result = await _generate_response_and_close_plan(state, model, "sufficient_evidence")
    assert ("remediation" in result) is (variation == "valid")
    # Checkpoint events are validated independently even if they carry a stale proposal.
    event = AIOpsService()._format_replanner_event({**result, "remediation": proposal})
    assert ("remediation" in event) is (variation == "valid")
    if variation == "conflict":
        assert event["termination_reason"] == "incomplete_diagnosis"


def call(key, name="query_cpu_metrics", **args):
    return {"id": key, "name": name, "args": {"service_name": "checkout", **args}}


async def run_reads(monkeypatch, batches, *, previous=0):
    executed, replies = [], []

    @tool
    async def query_cpu_metrics(service_name: str) -> dict:
        """Fake production CPU probe."""
        executed.append(service_name)
        return reading()

    class Script(ToolModel):
        async def ainvoke(self, messages):
            replies[:] = [m.tool_call_id for m in messages if isinstance(m, ToolMessage)]
            if batches:
                return AIMessage(content="", tool_calls=batches.pop(0))
            return AIMessage(content="done")

    execute = await setup_executor(monkeypatch, Script(), [query_cpu_metrics])
    state = {
        "plan": ["collect", "report"],
        "task_scope": "task-a",
        "target_service": "checkout",
        "evidence": [{}] * previous,
    }
    result = await execute(state)
    return result, executed, replies


@pytest.mark.asyncio
async def test_duplicate_alias_requests_acknowledged_without_extra_observations(monkeypatch):
    batch = [call("a"), call("b", "query_service_metric", metric="cpu", interval="1m")]
    result, executed, replies = await run_reads(monkeypatch, [batch])
    assert executed == ["checkout"] and replies == ["a", "b"]
    assert len(result["evidence"]) == 1
    event = AIOpsService()._format_executor_event(result)
    assert event["tool_guard_events"] == [{"rule": "duplicate_read", "count": 1}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("batches", "previous", "reason"),
    [
        ([[call("a"), call("b", service_name="billing")]], 0, "query_target_mismatch"),
        ([[call("a"), call("a")]], 0, "invalid_tool_call_id"),
        ([[call("a", start_time="2026-02-02", end_time="2026-01-01")]], 0, "invalid_metric_window"),
        ([[call("a", "query_service_logs", limit=101)]], 0, "invalid_log_window"),
        ([[call(str(i)) for i in range(9)]], 0, "tool_batch_limit"),
        ([[call("a")]], MAX_TASK_ATTEMPTS, "tool_attempt_limit"),
        ([[call("a")], [call("b")], [call("c")]], 0, "repeated_queries"),
    ],
)
async def test_bad_batch_stops_before_dispatch_and_reports_reason(
    monkeypatch, batches, previous, reason
):
    result, executed, _ = await run_reads(monkeypatch, batches, previous=previous)
    assert executed == (["checkout"] if reason == "repeated_queries" else [])
    assert result["tool_stop_reason"] == reason
    report = await replanner({**result, "task_scope": "task-a"})
    assert report["termination_reason"] == reason
    assert report["diagnosis_result"]["next_checks"]
    assert report["diagnosis_result"]["outcome"] == (
        "budget_exhausted" if reason.endswith("_limit") else "insufficient_evidence"
    )
    assert report["plan"] == [] and report["skipped_steps"] == ["report"]
    assert "remediation" not in report


def test_dependency_failure_displays_only_local_refs():
    with diagnosis_runtime(DiagnosisRuntime(task_scope="task-a", target_service="checkout")):
        result = _partial_result(
            {"evidence": [metric(), metric(task_scope="other", evidence_ref=OTHER)]},
            "dependency_failed",
            "tool_or_planning_failed",
        )
    assert result["diagnosis_result"]["observations"][0]["evidence_refs"] == [REF]
    assert OTHER not in result["response"].replace("\\-", "-")
    assert result["diagnosis_result"]["outcome"] == "dependency_failed"


def test_alert_prompt_matches_supported_log_arguments():
    prompt = build_alert_task(
        AlertmanagerAlert(status="firing", starts_at="2026-01-01T00:00:00Z"), "checkout", {}
    )
    assert set(query_service_logs.args) == {"service_name", "lookback_minutes", "limit"}
    assert "query_service_logs(service_name, lookback_minutes=15, limit=20)" in prompt
    assert "无法覆盖故障窗口" in prompt


@pytest.mark.asyncio
async def test_guard_event_terminates_real_graph_and_survives_checkpoint():
    class Script(ToolModel):
        async def ainvoke(self, messages):
            return AIMessage(
                content="",
                tool_calls=[
                    call("wrong-window", "query_service_logs", start_time="2026-01-01"),
                ],
            )

    service = AIOpsService()
    service.graph = service._build_graph(MemorySaver())
    runtime = DiagnosisRuntime(
        target_service="checkout",
        task_scope="test-guard",
        tools=[],
        model_factory=lambda **kwargs: Script(),
        initial_plan=("check logs", "report"),
    )
    with diagnosis_runtime(runtime):
        events = [event async for event in service.execute("check logs", "test-guard")]
    assert [event["type"] for event in events] == ["plan", "step_complete", "report", "complete"]
    assert events[1]["tool_guard_events"] == [{"rule": "invalid_log_window", "count": 1}]
    assert events[1]["tool_evidence"] == []
    assert events[2]["skipped_steps"] == ["report"]
    assert events[-1]["diagnosis_result"]["outcome"] == "insufficient_evidence"
    snapshot = await service.graph.aget_state({"configurable": {"thread_id": "test-guard"}})
    assert snapshot.values["diagnosis_result"]["termination_reason"] == "invalid_log_window"
