"""Offline contracts for the public evidence and abstention protocol."""

import pytest

from app.evaluation.public_evidence import EVIDENCE_VERSION, build_public_evidence
from app.evaluation.paired_public import decode_public


def item():
    return {
        "id": "case-1",
        "labels": (
            {"database": "数据库", "queue": "队列"},
            {"configuration": "配置错误", "saturation": "资源耗尽或限流"},
        ),
        "abstention_protocol": True,
    }


def test_public_evidence_is_observable_and_explicitly_incomplete():
    evidence = build_public_evidence(
        {
            "surfaces": ["api"],
            "signals": ["error_rate"],
            "symptom": "请求失败",
            "component": "database",
            "mechanism": "configuration",
            "cause": "must never cross the blind boundary",
        }
    )
    assert evidence["version"] == EVIDENCE_VERSION
    assert evidence["metrics"][0]["value"] == 1
    assert evidence["logs"][0]["message"] == "请求失败"
    assert evidence["changes"][0]["status"] == "unavailable"
    assert "time_series_metrics" in evidence["missing"]
    assert "database" not in str(evidence) and "configuration" not in str(evidence)


def test_missing_decision_is_inferred_only_from_safe_label_shapes():
    abstain = decode_public(
        item(),
        {"component": None, "mechanism": None, "confidence": 0.3, "abstention_reason": "缺少时序"},
    )
    assert abstain["decision"] == "abstain"
    diagnose = decode_public(
        item(),
        {"component": "queue", "mechanism": "saturation", "confidence": 0.8, "abstention_reason": None},
    )
    assert diagnose["decision"] == "diagnose" and diagnose["confirmed"] is False


def test_unknown_labels_are_safe_abstentions_and_extra_fields_fail():
    result = decode_public(
        item(),
        {
            "component": "migration",
            "mechanism": "maintenance",
            "confidence": 0.8,
            "abstention_reason": None,
        },
    )
    assert result["decision"] == "abstain"
    assert result["component"] is None and result["mechanism"] is None
    with pytest.raises(ValueError):
        decode_public(item(), {"decision": "abstain", "component": None, "mechanism": None, "confidence": 0.2, "abstention_reason": "x", "extra": 1})
