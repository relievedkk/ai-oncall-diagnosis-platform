"""Exercise bounded triage with synthetic packets, never deployment data."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.agent.aiops.diagnostic_lead import investigation_lead


def packet(gap=0.35):
    def option(alias, score, fault):
        return {
            "id": "h" + alias,
            "service": alias,
            "fault": fault,
            "retrieval_score": score,
            "eligible": False,
            "candidate_supported": True,
            "support": [alias + "-metric"],
            "opposition": [alias + "-log"],
            "contrast": [alias + "-peer"],
            "gaps": ["not-confirmed"],
        }

    return SimpleNamespace(
        payload={
            "services": {
                "a": {"name": "billing", "independently_supported": True},
                "b": {"name": "worker", "independently_supported": True},
            },
            "hypotheses": [option("a", 1.0, "delay"), option("b", 1.0 - gap, "cpu")],
        }
    )


@pytest.mark.parametrize(
    ("gap", "decision", "service", "fault", "expected", "review"),
    [
        (0.1, "unknown", None, None, "billing", "abstained"),
        (0.1, "service_only", "worker", None, "worker", "service_only"),
        (0.35, "service_only", "worker", None, "billing", "disagrees"),
        (0.35, "candidate", "worker", "cpu", "worker", "agrees"),
        (0.51, "candidate", "worker", "cpu", "billing", "disagrees"),
        (0.5, "candidate", "worker", "cpu", "billing", "disagrees"),
    ],
)
def test_reviewer_breaks_close_calls_but_cannot_confirm(
    gap, decision, service, fault, expected, review
):
    data = packet(gap)
    original = deepcopy(data.payload)
    lead = investigation_lead(data, service=service, fault=fault, decision=decision)
    assert lead["service"] == expected
    assert lead["review"] == review
    assert lead["status"] == "investigate_only" and "confirmed" not in lead
    hypothesis = next(h for h in original["hypotheses"] if h["id"] == lead["hypothesis_id"])
    assert lead["fault"] == hypothesis["fault"]
    for key in ("support", "opposition", "contrast", "gaps"):
        assert lead[key] == hypothesis[key]
        lead[key].clear()
    assert data.payload == original


@pytest.mark.parametrize("change", [{"support": []}, {"candidate_supported": False}])
def test_no_vote_overrides_missing_support(change):
    data = packet()
    leader, other = data.payload["hypotheses"]
    other.update(change)
    choice = {"service": "worker", "fault": "cpu", "decision": "candidate"}
    result = investigation_lead(data, **choice)
    assert result["service"] == "billing" and result["review"] == "disagrees"
    leader.update(change)
    assert investigation_lead(data, **choice) is None


def test_localization_and_confirmation_are_independent_from_lead_order():
    data = packet()
    data.payload["services"]["b"]["independently_supported"] = False
    lead = investigation_lead(data, service="worker", fault="cpu", decision="candidate")
    assert lead["service"] == "worker"
    assert lead["localized"] is False and lead["status"] == "investigate_only"


@pytest.mark.parametrize(
    ("decision", "service", "fault"),
    [
        ("confirmed", "billing", "delay"),
        ("unknown", "billing", None),
        ("unknown", None, "cpu"),
        ("candidate", "billing", None),
        ("candidate", None, "cpu"),
        ("candidate", "billing", "cpu"),
        ("candidate", "outside", "delay"),
        ("service_only", "outside", None),
        ("service_only", "billing", "delay"),
    ],
)
def test_rejects_malformed_review_or_invented_pair(decision, service, fault):
    with pytest.raises(ValueError):
        investigation_lead(packet(), service=service, fault=fault, decision=decision)


@pytest.mark.parametrize("score", [float("inf"), float("-inf"), float("nan")])
def test_nonfinite_scores_never_enter_ranking(score):
    data = packet()
    data.payload["hypotheses"][1]["retrieval_score"] = score
    with pytest.raises(ValueError, match="nonfinite_score"):
        investigation_lead(data, service=None, fault=None, decision="unknown")
