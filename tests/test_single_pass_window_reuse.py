"""Window reuse must preserve trace completeness and per-window evidence."""

from types import SimpleNamespace

import pandas as pd
import pytest

from app.core.single_pass import ObservationWindow
from app.evaluation import single_pass_events as logs
from app.evaluation.single_pass_traces import trace_facts


def window(t=100):
    return ObservationWindow(start=t - 10, incident=t, end=t + 10)


def test_cache_reuses_classification_only_and_never_merges_services_or_periods(monkeypatch):
    frame = pd.DataFrame(
        {
            "timestamp": pd.Series([90, 93, 99, 101, 105, 110, 111, 115, pd.NA], dtype="Int64"),
            "container_name": ["api", "api", "db", "db", "api", "db", "api", "db", "db"],
            "message": ["ERROR request rejected"] * 9,
        }
    )
    view = SimpleNamespace(case_id="test", l=frame, services=["api", "db"])
    original = frame.copy(deep=True)
    baseline = [logs.log_facts(view, window(t)) for t in (100, 105)]
    seen = []
    actual = logs._classify

    def classify(text):
        seen.append(text)
        return actual(text)

    monkeypatch.setattr(logs, "_classify", classify)
    within_one_audit = logs.WindowClassifications()
    for at, expected in zip((100, 105), baseline, strict=True):
        facts = logs.log_facts(view, window(at), classifications=within_one_audit)
        assert facts == expected
    assert len(seen) == 1
    api1, api2 = [next(f.data for f in facts if f.service == "api") for facts in baseline]
    assert (api1["before_count"], api1["after_count"]) == (2, 1)
    assert (api2["before_count"], api2["after_count"]) == (0, 2)
    logs.log_facts(view, window())
    assert len(seen) == 2
    pd.testing.assert_frame_equal(frame, original)


def test_budget_exhaustion_only_affects_reuse(monkeypatch):
    calls = []
    actual = logs._classify

    def classify(text):
        calls.append(text)
        return actual(text)

    monkeypatch.setattr(logs, "_classify", classify)
    cache = logs.WindowClassifications(max_items=1)
    a = "ERROR transient"
    b = "timeout after 800 ms"
    assert cache(a) == actual(a)
    assert cache(b) == cache(b) == actual(b)
    assert cache(a) == actual(a)
    assert calls == [a, b, b]
    tiny = logs.WindowClassifications(max_bytes=1)
    assert tiny(a) == tiny(a) == actual(a)
    assert calls == [a, b, b, a, a]


def test_sampling_cache_rejects_control_rows_before_truncation_and_classification():
    frame = pd.DataFrame(
        {
            "timestamp": [99, 100, 101],
            "container_name": ["api"] * 3,
            "message": ["a" * 4096, "a" * 4096 + "fault injection", "a" * 4096 + "ok"],
        }
    )
    view = SimpleNamespace(case_id="test", l=frame, services=["api"])
    facts = logs.log_facts(view, window(), classifications=logs.WindowClassifications())
    coverage = next(f.data for f in facts if f.family == "coverage")
    assert coverage["excluded_control_rows"] == 1 and coverage["oversized_rows"] == 1
    assert coverage["processed_rows"] == 2
    assert next(f.data for f in facts if f.family != "coverage")["after_count"] == 1


@pytest.mark.parametrize("field", ["startTimeMillis", "duration"])
def test_nullable_trace_child_never_becomes_evidence_of_parent_self_time(field):
    frame = pd.DataFrame(
        {
            "traceID": pd.Series(["t", "t", "outside"], dtype="string"),
            "spanID": pd.Series(["p", "child", "invisible"], dtype="string"),
            "parentSpanID": ["", "p", ""],
            "operationName": ["service", "rpc", "outside"],
            "serviceName": ["api", "db", "db"],
            "startTimeMillis": pd.Series([101000, 101010, 140000], dtype="Int64"),
            "duration": pd.Series([500000, 20000, 20000], dtype="Int64"),
            "statusCode": pd.Series([200, 503, pd.NA], dtype="Int64"),
            "unused_column": ["a", "b", "c"],
        }
    )
    frame.loc[1, field] = pd.NA
    original = frame.copy(deep=True)
    view = SimpleNamespace(case_id="test", services=["api", "db"], t=frame)
    facts = trace_facts(view, window(), status_semantics="http")
    assert all(f.family != "edge" for f in facts)
    coverage = next(f.data for f in facts if f.family == "coverage")
    assert coverage["incomplete_traces"] == 1
    assert coverage["visible_valid_spans"] == 1
    assert coverage["invalid_numeric_rows"] == 1
    parent = next(f.data for f in facts if f.family == "operation")
    assert parent["after_self_spans"] == 0
    assert parent["after_known_status"] == 1
    pd.testing.assert_frame_equal(frame, original)


def test_opaque_status_and_duplicate_ids_do_not_create_call_edges():
    rows = [
        {
            "traceID": "t",
            "spanID": "root",
            "parentSpanID": "",
            "serviceName": "api",
            "startTimeMillis": 101000,
            "duration": 500000,
            "operationName": "rpc",
            "statusCode": "500",
        },
        {
            "traceID": "t",
            "spanID": "c",
            "parentSpanID": "root",
            "serviceName": "db",
            "startTimeMillis": 101010,
            "duration": 20000,
            "operationName": "rpc",
            "statusCode": 2,
        },
    ]
    view = SimpleNamespace(
        case_id="test",
        services=["api", "db"],
        t=pd.DataFrame([*rows, {**rows[1], "duration": float("nan")}]),
    )
    facts = trace_facts(view, window())
    assert not any(f.family == "edge" for f in facts)
    assert next(f.data for f in facts if f.family == "coverage")["duplicate_rows"] == 2
    parent = next(f.data for f in facts if f.family == "operation")
    assert parent["after_self_spans"] == 0 and parent["after_known_status"] == 0
