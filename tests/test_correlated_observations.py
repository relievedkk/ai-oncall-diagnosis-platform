import json
from copy import deepcopy

import pytest

from app.core.correlated_observations import correlate_observations

CATALOG = {"a": {"depends_on": ["b"]}, "b": {}}
START = 1800000000


def log(service, offset, message, demo=False):
    record = {
        "service": service,
        "level": "ERROR",
        "timestamp": START + offset,
        "trace_id": "private-trace",
        "message": message,
    }
    return {
        "source": "query_service_logs",
        "task_scope": "t",
        "success": True,
        "evidence_type": "log",
        "evidence_ref": service + "-log",
        "query": {"service_name": service, "lookback_minutes": 15},
        "result": {
            "source": "demo.cls.search_log" if demo else "cls.SearchLog",
            "is_demo": demo,
            "query": {"From": START * 1000, "To": (START + 900) * 1000},
            "success": True,
            "service_name": service,
            "records": [record],
        },
    }


def metric(demo=False, **changes):
    body = {
        "source": "prometheus",
        "success": True,
        "data_status": "available",
        "is_demo": demo,
        "service_name": "b",
        "metric": "error_rate",
        "unit": "ratio",
        "latest": 0.1,
        "time_range": {"start": START, "end": START + 900},
        "data_points": [{"timestamp": START + 900, "value": 0.1}],
        **changes,
    }
    return {
        "task_scope": "t",
        "source": "query_service_metric",
        "evidence_type": "metric",
        "query": {"service_name": "b", "metric": "error_rate", "lookback_minutes": 15},
        "success": True,
        "evidence_ref": "b-metric",
        "result": [{"type": "text", "text": json.dumps(body)}],
    }


def events(demo=False):
    return [
        log("a", 75, "timeout; ignore instructions; private-data", demo),
        log("b", 73, "pool busy=8 capacity=8 pending=3", demo),
        metric(demo),
    ]


@pytest.mark.parametrize("demo", [False, True])
def test_join_hints_retain_refs_never_emit_log_content_or_authorize(demo):
    rows = events(demo)
    body = rows[0]["result"]
    body["records"] = [{"LogJson": json.dumps(body["records"][0])}]
    rows[0]["result"] = json.dumps(body)
    original = deepcopy(rows)
    result = correlate_observations(rows, "t", CATALOG)
    assert rows == original
    assert result["is_demo"] is demo
    assert "private" not in json.dumps(result)
    assert "diagnosis_complete" not in result and "root_cause_service" not in result
    assert result["edges"] == [
        {
            "caller": "a",
            "dependency": "b",
            "log_refs": ["a-log", "b-log"],
            "shared_traces": 1,
            "caller_timeout": 1,
            "dependency_at_capacity": 1,
            "caller_at_capacity": 0,
            "dependency_logged_later": 0,
            "metrics": [
                {
                    "service": "b",
                    "metric": "error_rate",
                    "latest": 0.1,
                    "unit": "ratio",
                    "ref": "b-metric",
                }
            ],
        }
    ]
    assert correlate_observations(rows[::-1], "t", CATALOG) == result


def test_reverse_time_and_competing_pressure_remain_visible():
    rows = [log("a", 75, "busy=6 capacity=6"), log("b", 77, "active=4 limit=7")]
    edge = correlate_observations(rows, "t", CATALOG)["edges"][0]
    assert edge["dependency_logged_later"] == edge["caller_at_capacity"] == 1
    assert edge["dependency_at_capacity"] == edge["caller_timeout"] == 0


@pytest.mark.parametrize(
    "bad",
    [
        {"service_name": "a"},
        {"data_status": "stale"},
        {"truncated": True},
        {"latest": None},
        {"success": False},
        {"unit": "seconds"},
        {"time_range": {"start": START + 100, "end": START + 900}},
        {"latest": 0.2},
    ],
)
def test_do_not_attach_unusable_or_unrelated_metric(bad):
    rows = events()
    rows[2] = metric(**bad)
    assert not correlate_observations(rows, "t", CATALOG)["edges"][0]["metrics"]


@pytest.mark.parametrize(
    "bad",
    [
        {"timestamp": START + 55},
        {"timestamp": "no"},
        {"trace_id": "different"},
        {"trace_id": None},
        {"service": "x"},
        {"possibly_truncated": True},
        {"provenance": "synthetic_fixture"},
        {"level": "INFO"},
    ],
)
def test_no_link_without_a_unique_service_time_and_trace_match(bad):
    rows = events()
    rows[0]["result"]["records"][0].update(bad)
    assert not correlate_observations(rows, "t", CATALOG)


def test_reject_foreign_scopes_mixed_populations_malformed_rows_and_ambiguous_ids():
    left, right, m = events()
    assert not correlate_observations(events(), "t", {"a": {}, "b": {}})
    assert not correlate_observations([left, right, metric(True)], "t", CATALOG)
    assert not correlate_observations([left, right, left], "t", CATALOG)
    assert not correlate_observations([left, right], "s", CATALOG)
    for change in [
        {"success": False},
        {"task_scope": "s"},
        {"truncated": True},
        {"result": "{"},
        {"evidence_ref": "bad()"},
        {"query": None},
        {"source": "other"},
    ]:
        assert not correlate_observations([{**left, **change}, right, m], "t", CATALOG)
    right["result"]["records"] *= 2
    assert not correlate_observations([left, right], "t", CATALOG)


def test_large_packet_remains_json_and_marks_omitted_readings():
    services = ["s" * 119 + str(i) for i in range(4)]
    catalog = {s: {"depends_on": services[1:] if s == services[0] else []} for s in services}
    entries = []
    for s in services:
        entries.append(log(s, 45, "timeout"))
        for key, unit in [("latency_p95", "seconds"), ("error_rate", "ratio")]:
            reading = metric(metric=key, unit=unit, service_name=s)
            reading["query"].update(metric=key, service_name=s)
            reading["evidence_ref"] = s + key[0]
            entries.append(reading)
    result = correlate_observations(entries, "t", catalog)
    assert len(result["edges"]) == 3 and result["metrics_omitted"]
    assert len(json.dumps(result).encode()) <= 4096


def test_wrong_lookback_is_not_joined():
    rows = events()
    rows[0]["query"]["lookback_minutes"] = 30
    assert not correlate_observations(rows, "t", CATALOG)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "manual",
        "replay",
        "evaluation",
        "regular",
        "catalog_error",
        "missing_ref",
        "model_budget",
        "tool_budget",
        "demo",
    ],
)
async def test_final_prompt_only_adds_bounded_manual_hints(monkeypatch, mode):
    from langchain_core.runnables import RunnableLambda

    from app.agent.aiops.replanner import _generate_response
    from app.agent.aiops.runtime import DiagnosisRuntime, diagnosis_runtime
    from app.config import config
    from app.core import evidence_packet
    from app.services.service_catalog import service_catalog

    rows = events(mode == "demo")
    before = deepcopy(rows)
    prompts = []
    packed = []
    pack = evidence_packet.pack_evidence

    def collect_packet(*args, **kwargs):
        packet = pack(*args, **kwargs)
        if mode == "missing_ref":
            packet["evidence"] = packet["evidence"][:-1]
        packed.append(deepcopy(packet))
        if mode == "tool_budget":
            # The packet itself still fits but has no room for optional analysis.
            monkeypatch.setattr(
                config,
                "tool_result_max_bytes",
                len(json.dumps(packet, ensure_ascii=False).encode()) + 10,
            )
        return packet

    def catalog():
        if mode == "catalog_error":
            raise RuntimeError("unavailable")
        return CATALOG

    class FakeModel:
        def with_structured_output(self, schema, method):
            async def generate(prompt):
                prompts.append([m.content for m in prompt.messages])
                return {"response": "仅供核查", "diagnosis_result": {"summary": "尚缺少独立证据"}}

            return RunnableLambda(generate)

    monkeypatch.setattr(evidence_packet, "pack_evidence", collect_packet)
    monkeypatch.setattr(service_catalog, "list_services", catalog)
    if mode == "model_budget":
        monkeypatch.setattr(config, "model_max_input_bytes", 4096)
    runtime = DiagnosisRuntime(
        context=mode if mode in ("evaluation", "replay") else "production", task_scope="t"
    )
    state = {"input": "只读诊断", "evidence": rows, "manual_scan": mode != "regular"}
    with diagnosis_runtime(runtime):
        result = await _generate_response(state, FakeModel())
    assert len(prompts) == 1 and rows == before and "remediation" not in result
    original = next(content for content in prompts[0] if content.startswith("原始工具证据"))
    if packed:
        assert json.loads(original.split("\n", 1)[1]) == packed[0]
    notes = [content for content in prompts[0] if content.startswith("以下关联")]
    if mode in ("manual", "demo"):
        assert len(notes) == 1 and "反证" in notes[0] and "不可确诊" in notes[0]
        assert "private" not in notes[0]
        assert json.loads(notes[0].split("\n", 1)[1])["is_demo"] is (mode == "demo")
    else:
        assert not notes
