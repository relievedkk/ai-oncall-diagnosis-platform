"""Selective diagnosis gates shared by the public blind benchmark.

The gate never invents a label. It either keeps the model proposal or converts
it into an auditable abstention when the proposal lacks independent evidence,
stage confidence, or agrees with a strong historical counter-signal.
"""

from __future__ import annotations


EVIDENCE_TYPES = {"metrics", "logs", "changes", "dependencies", "user_impact", "history"}


def _abstain(prediction: dict, reason: str) -> dict:
    result = dict(prediction)
    result.update(
        decision="abstain",
        component=None,
        mechanism=None,
        abstention_reason=reason[:240],
        gate_passed=False,
    )
    return result


def apply_evidence_gate(item: dict, prediction: dict) -> dict:
    """Return the publishable proposal while preserving raw fields.

    Public postmortems are intentionally low-evidence. The gate is therefore
    selective and conservative. Historical consensus is a tie-breaker only.
    It can force abstention when it strongly disagrees with the model, but it
    never replaces the model's answer with a hidden answer key.
    """

    if not item.get("enhanced_protocol"):
        return {**prediction, "gate_passed": prediction.get("decision") != "abstain"}
    if prediction.get("decision") == "abstain":
        return {**prediction, "gate_passed": False}

    refs = {
        value for value in prediction.get("evidence_refs", []) if value in EVIDENCE_TYPES
    }
    component_conf = prediction.get("component_confidence", prediction.get("confidence", 0.0))
    mechanism_conf = prediction.get("mechanism_confidence", prediction.get("confidence", 0.0))
    confidence = prediction.get("confidence", 0.0)
    if len(refs) < 2:
        return _abstain(prediction, "证据引用少于两类独立观测，无法发布候选诊断")
    if min(component_conf, mechanism_conf, confidence) < 0.6:
        return _abstain(prediction, "组件或故障机理置信度低于发布门槛")

    consensus = item.get("historical_consensus") or {}
    top = consensus.get("top_pair")
    if (
        isinstance(top, list)
        and len(top) == 2
        and consensus.get("support", 0.0) >= 0.62
        and consensus.get("margin", 0.0) >= 0.18
        and tuple(top) != (prediction.get("component"), prediction.get("mechanism"))
    ):
        return _abstain(prediction, "模型结论与高一致性历史反例冲突")
    return {**prediction, "gate_passed": True}
