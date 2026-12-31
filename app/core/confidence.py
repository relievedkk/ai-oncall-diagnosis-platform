"""Evidence-derived confidence and fail-safe abstention policy.

The model's self-reported probability is intentionally ignored.  Confidence is
calculated from independently collected evidence, hypothesis support and
contradictions so it can be audited and calibrated without trusting prose.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

CALIBRATION_VERSION = "evidence-beta-v1"
DEFAULT_ABSTAIN_THRESHOLD = 0.62


@dataclass(frozen=True)
class ConfidenceDecision:
    score: float
    band: str
    abstain: bool
    reason: str


def _clamp(value: float) -> float:
    return round(max(0.0, min(1.0, value)), 4)


def calibrate_result(
    result: dict[str, Any],
    *,
    observed_refs: set[str],
    issues: list[str],
    threshold: float = DEFAULT_ABSTAIN_THRESHOLD,
) -> ConfidenceDecision:
    """Return a conservative confidence score from normalized evidence.

    The score is a calibrated policy score, not a claim that the causal label
    is correct.  It rewards independent support and penalizes validation
    issues.  A production caller must treat a score below the threshold as an
    abstention.
    """

    score = 0.0
    outcome = result.get("outcome")
    root = bool(str(result.get("root_cause_service", "")).strip())
    fault = str(result.get("fault_type", "unknown"))
    cause_refs = set(result.get("cause_evidence_refs") or ()) & observed_refs
    hypotheses = result.get("hypotheses") or []
    supported = [
        h
        for h in hypotheses
        if isinstance(h, dict)
        and h.get("status") == "supported"
        and set(h.get("supporting_refs") or ()) & observed_refs
    ]
    comparisons = result.get("candidate_comparisons") or []
    opposing = sum(bool(set(h.get("opposing_refs") or ()) & observed_refs) for h in hypotheses if isinstance(h, dict))

    if outcome == "diagnosed":
        score += 0.10
    if root:
        score += 0.15
    if fault != "unknown":
        score += 0.10
    score += min(0.25, 0.08 * len(observed_refs))
    score += min(0.18, 0.12 * len(cause_refs))
    if supported:
        score += 0.15
    if len(comparisons) >= 2:
        score += 0.07
    if opposing:
        score += min(0.05, 0.02 * opposing)
    if result.get("diagnosis_complete") is True:
        score += 0.10
    score -= min(0.30, 0.05 * len(issues))
    score = _clamp(score)

    if score >= 0.80:
        band = "high"
    elif score >= threshold:
        band = "medium"
    else:
        band = "low"

    reasons: list[str] = []
    if not root:
        reasons.append("缺少单一根因服务")
    if fault == "unknown":
        reasons.append("故障机理仍为 unknown")
    if not cause_refs:
        reasons.append("没有与根因直接关联的观测证据")
    if not supported:
        reasons.append("没有引用观测证据的 supported 假设")
    if issues:
        reasons.append(f"验证问题 {len(issues)} 项")
    if score < threshold:
        reasons.append(f"校准分数 {score:.2f} 低于弃答阈值 {threshold:.2f}")
    return ConfidenceDecision(
        score=score,
        band=band,
        abstain=score < threshold,
        reason="；".join(reasons)[:500],
    )
