import json

from app.core.mechanism_observations import mechanism_observations

START = 1800000000
CATALOG = {"api": {}, "db": {}}


def log_row(message, *, service="api", demo=False, ref="api-log"):
    record = {
        "service": service,
        "level": "ERROR",
        "timestamp": START + 5,
        "trace_id": "trace-1",
        "message": message,
    }
    return {
        "source": "query_service_logs",
        "task_scope": "scope-1",
        "success": True,
        "evidence_type": "log",
        "evidence_ref": ref,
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


def latency_row(*, values, ref="api-latency", demo=False):
    points = [{"timestamp": START + i * 60, "value": value} for i, value in enumerate(values)]
    body = {
        "source": "prometheus",
        "is_demo": demo,
        "success": True,
        "data_status": "available",
        "service_name": "api",
        "metric": "latency_p95",
        "unit": "seconds",
        "latest": values[-1],
        "time_range": {"start": START, "end": START + 900, "step_seconds": 60},
        "data_points": points,
        "missing_slots": 0,
        "partial_slots": 0,
    }
    return {
        "source": "query_service_metric",
        "task_scope": "scope-1",
        "success": True,
        "evidence_type": "metric",
        "evidence_ref": ref,
        "query": {"service_name": "api", "metric": "latency_p95", "lookback_minutes": 15},
        "result": [{"type": "text", "text": json.dumps(body)}],
    }


def test_direct_codes_wait_and_packet_counters_are_bounded_and_refed():
    row = log_row(
        "db pool checkout timed out busy=40 capacity=40 pending=16 "
        "lost_packets=3 retransmits=2 EMFILE ENOSPC EIO"
    )
    result = mechanism_observations([row], "scope-1", CATALOG)
    assert result["is_demo"] is False
    assert {signal["kind"] for signal in result["signals"]} == {
        "direct_error_code",
        "connection_wait",
        "packet_retransmission",
    }
    assert {signal["code"] for signal in result["signals"] if signal["kind"] == "direct_error_code"} == {
        "EIO",
        "EMFILE",
        "ENOSPC",
    }
    assert all(signal["ref"] == "api-log" for signal in result["signals"])
    assert "pool checkout" not in json.dumps(result)
    assert len(json.dumps(result, ensure_ascii=False).encode()) <= 4096


def test_oom_and_recovery_are_independent_observations():
    result = mechanism_observations(
        [
            log_row("kernel: Out of memory: Killed process 1234", ref="api-oom"),
            latency_row(
                values=[0.1, 0.1, 0.1, 0.5, 0.6, 0.55, 0.5, 0.45, 0.4, 0.35, 0.3, 0.25, 0.2, 0.15, 0.1, 0.1],
                ref="api-lat",
            ),
        ],
        "scope-1",
        CATALOG,
    )
    kinds = {signal["kind"] for signal in result["signals"]}
    assert kinds == {"kernel_oom_signal", "latency_recovery"}
    recovery = next(signal for signal in result["signals"] if signal["kind"] == "latency_recovery")
    assert recovery["latest"] == 0.1
    assert "不能证明" in recovery["counter_evidence"]


def test_malformed_failed_truncated_or_mixed_population_is_ignored():
    failed = log_row("EMFILE")
    failed["result"]["success"] = False
    assert mechanism_observations([failed], "scope-1", CATALOG) == {}
    mixed = [log_row("EMFILE"), log_row("ENOSPC", demo=True, ref="api-demo")]
    assert mechanism_observations(mixed, "scope-1", CATALOG) == {}


def test_generic_oom_timeout_and_retransmit_without_direct_markers_do_not_promote():
    row = log_row("request failed; oom=maybe retransmit later")
    assert mechanism_observations([row], "scope-1", CATALOG) == {}
