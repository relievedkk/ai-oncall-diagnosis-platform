from dataclasses import dataclass

import pytest

from app.evaluation.service_first_candidates import score_first_hypotheses, service_first_hypotheses


@dataclass(frozen=True)
class Candidate:
    service: str
    fault: str
    score: float


def test_supported_service_gets_a_slot_before_higher_scoring_unsupported_service():
    candidates = [
        Candidate("s1", "cpu", 12),
        Candidate("s2", "mem", 11),
        Candidate("s3", "disk", 10),
    ]

    result = service_first_hypotheses(candidates, {"s1": False, "s2": True, "s3": False}, limit=2)

    assert [(c.service, c.fault) for c in result] == [("s2", "mem")]


def test_each_supported_service_is_represented_then_alternatives_fill_remaining_slots():
    candidates = [
        Candidate("s1", "cpu", 7),
        Candidate("s1", "mem", 6),
        Candidate("s2", "disk", 10),
        Candidate("s2", "loss", 9),
        Candidate("s3", "delay", 8),
    ]

    result = service_first_hypotheses(candidates, {"s1": True, "s2": True, "s3": False}, limit=4)

    assert [(c.service, c.fault) for c in result] == [
        ("s2", "disk"),
        ("s1", "cpu"),
        ("s2", "loss"),
        ("s1", "mem"),
    ]
    assert all(c.service != "s3" for c in result)


def test_no_supported_service_falls_back_to_score_order():
    candidates = [Candidate("s1", "cpu", 3), Candidate("s2", "mem", 8)]

    result = service_first_hypotheses(candidates, {"s1": False, "s2": False}, limit=2)

    assert [(c.service, c.fault) for c in result] == [("s2", "mem"), ("s1", "cpu")]


def test_score_first_preserves_global_order_without_service_substitution():
    candidates = [Candidate("s1", "cpu", 12), Candidate("s2", "mem", 11), Candidate("s3", "disk", 10)]
    assert score_first_hypotheses(candidates, limit=2) == tuple(candidates[:2])


@pytest.mark.parametrize("limit", [0, 31])
def test_rejects_invalid_limit(limit):
    with pytest.raises(ValueError, match="invalid_hypothesis_limit"):
        service_first_hypotheses([Candidate("s1", "cpu", 1)], {"s1": True}, limit=limit)
