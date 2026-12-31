"""Contract tests for the selective enhanced public diagnosis protocol."""

from app.evaluation.evidence_gate import apply_evidence_gate
from app.evaluation.paired_public import decode_public, historical_consensus


def enhanced_item():
    return {
        "id": "case-1",
        "labels": (
            {"database": "数据库", "queue": "队列"},
            {"configuration": "配置错误", "saturation": "资源耗尽或限流", "query": "查询或事务开销"},
        ),
        "abstention_protocol": True,
        "enhanced_protocol": True,
        "historical_consensus": {
            "top_pair": ["queue", "saturation"],
            "support": 0.80,
            "margin": 0.40,
        },
    }


def prediction(**overrides):
    value = {
        "decision": "diagnose",
        "component": "database",
        "mechanism": "query",
        "confidence": 0.8,
        "component_confidence": 0.8,
        "mechanism_confidence": 0.7,
        "evidence_refs": ["metrics", "logs"],
        "missing_evidence": ["changes"],
        "disconfirming_evidence": "没有部署时间线",
        "abstention_reason": "",
    }
    value.update(overrides)
    return value


def test_enhanced_decoder_requires_stage_and_evidence_fields():
    decoded = decode_public(enhanced_item(), prediction())
    assert decoded["decision"] == "diagnose"
    assert decoded["component_confidence"] == 0.8
    assert decoded["evidence_refs"] == ["metrics", "logs"]


def test_gate_abstains_on_strong_historical_conflict():
    gated = apply_evidence_gate(enhanced_item(), prediction())
    assert gated["decision"] == "abstain"
    assert gated["gate_passed"] is False
    assert gated["component"] is None


def test_gate_keeps_supported_proposal():
    item = enhanced_item()
    item["historical_consensus"] = {"top_pair": ["database", "query"], "support": 0.4, "margin": 0.1}
    gated = apply_evidence_gate(item, prediction())
    assert gated["decision"] == "diagnose"
    assert gated["gate_passed"] is True


def test_gate_rejects_single_evidence_reference():
    gated = apply_evidence_gate(enhanced_item(), prediction(evidence_refs=["metrics"]))
    assert gated["decision"] == "abstain"
    assert "两类" in gated["abstention_reason"]


def test_consensus_contains_only_reference_observations():
    history = [
        {
            "id": "private-id",
            "surfaces": ["webhooks"],
            "signals": ["delay"],
            "symptom": "回调延迟",
            "component": "queue",
            "mechanism": "saturation",
        }
    ]
    result = historical_consensus(history, history[0])
    assert result["top_pair"] == ["queue", "saturation"]
    assert all("cause" not in str(value) for value in result.values())
