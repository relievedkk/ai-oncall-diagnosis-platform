from app.core.confidence import CALIBRATION_VERSION, calibrate_result
from app.core.diagnosis_result import normalize_result


def _evidence():
    return [
        {
            "evidence_ref": "metric-1",
            "task_scope": "case-1",
            "source": "query_metrics",
            "evidence_type": "metric",
            "service_name": "checkout",
            "success": True,
            "observed_at": "2026-01-01T00:00:00Z",
            "result": {"success": True, "data_points": [{"timestamp": 1, "value": 99}]},
        }
    ]


def test_low_evidence_is_explicitly_abstained_in_production():
    result = normalize_result(
        {
            "outcome": "diagnosed",
            "root_cause_service": "checkout",
            "fault_type": "cpu",
            "cause_evidence_refs": [],
            "hypotheses": [],
        },
        _evidence(),
        task_scope="case-1",
        context="production",
        enforce_abstention=True,
    )
    assert result["confidence_calibration"] == CALIBRATION_VERSION
    assert result["outcome"] == "insufficient_evidence"
    assert result["root_cause_service"] == ""
    assert result["abstention_reason"]
    assert result["termination_reason"] == "confidence_abstention"


def test_high_quality_evidence_can_pass_calibration():
    evidence = _evidence() + [
        {
            "evidence_ref": "metric-2",
            "task_scope": "case-1",
            "source": "query_metrics",
            "evidence_type": "metric",
            "service_name": "checkout",
            "success": True,
            "observed_at": "2026-01-01T00:00:01Z",
            "result": {"success": True, "data_points": [{"timestamp": 2, "value": 98}]},
        },
        {
            "evidence_ref": "metric-3",
            "task_scope": "case-1",
            "source": "query_metrics",
            "evidence_type": "metric",
            "service_name": "checkout",
            "success": True,
            "observed_at": "2026-01-01T00:00:02Z",
            "result": {"success": True, "data_points": [{"timestamp": 3, "value": 97}]},
        },
    ]
    raw = {
        "outcome": "diagnosed",
        "root_cause_service": "checkout",
        "fault_type": "cpu",
        "cause_evidence_refs": ["metric-1", "metric-2"],
        "candidate_comparisons": [
            {"description": "checkout", "service": "checkout", "fault_type": "cpu", "supporting_refs": ["metric-1"], "status": "supported"},
            {"description": "dependency", "service": "payments", "fault_type": "delay", "opposing_refs": ["metric-3"], "status": "rejected"},
        ],
        "hypotheses": [
            {"description": "cpu", "service": "checkout", "fault_type": "cpu", "supporting_refs": ["metric-1", "metric-2"], "status": "supported"}
        ],
    }
    result = normalize_result(raw, evidence, task_scope="case-1", context="production", enforce_abstention=True)
    assert result["outcome"] == "diagnosed"
    assert result["confidence"] >= 0.62
    assert result["abstention_reason"] == ""


def test_calibration_ignores_model_self_report():
    low = calibrate_result(
        {"outcome": "diagnosed", "root_cause_service": "", "fault_type": "unknown"},
        observed_refs=set(),
        issues=["bad evidence"],
    )
    high = calibrate_result(
        {"outcome": "diagnosed", "root_cause_service": "checkout", "fault_type": "cpu", "cause_evidence_refs": ["a"], "hypotheses": [{"status": "supported", "supporting_refs": ["a"]}], "diagnosis_complete": True},
        observed_refs={"a", "b", "c"},
        issues=[],
    )
    assert low.score < high.score
