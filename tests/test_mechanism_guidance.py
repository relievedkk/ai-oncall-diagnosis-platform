from app.evaluation.mechanism_guidance import build_mechanism_guidance


def test_direct_family_is_marked_for_changed_metric():
    payload = {
        "services": {"s1": {"name": "orders", "independently_supported": True}},
        "facts": {"e1": {"family": "socket", "values": [2, 1, True]}},
        "hypotheses": [
            {"id": "h1", "service": "s1", "fault": "socket", "support": ["e1"], "retrieval_score": 4}
        ],
    }
    row = build_mechanism_guidance(payload)["hypotheses"][0]
    assert row["direct_match"] is True
    assert row["direct_families"] == ["socket"]


def test_loss_without_loss_fact_is_marked_indirect():
    payload = {
        "services": {"s1": {"name": "orders", "independently_supported": True}},
        "facts": {"e1": {"family": "delay", "values": [2, 1, True]}},
        "hypotheses": [
            {"id": "h1", "service": "s1", "fault": "loss", "support": ["e1"], "retrieval_score": 4}
        ],
    }
    row = build_mechanism_guidance(payload)["hypotheses"][0]
    assert row["direct_match"] is False
    assert row["indirect_loss"] is True


def test_supported_direct_candidate_sorts_first():
    payload = {
        "services": {
            "s1": {"name": "orders", "independently_supported": False},
            "s2": {"name": "payment", "independently_supported": True},
        },
        "facts": {
            "e1": {"family": "delay", "values": [2, 1, True]},
            "e2": {"family": "cpu", "values": [2, 1, True]},
        },
        "hypotheses": [
            {"id": "h1", "service": "s1", "fault": "delay", "support": ["e1"], "retrieval_score": 99},
            {"id": "h2", "service": "s2", "fault": "cpu", "support": ["e2"], "retrieval_score": 1},
        ],
    }
    rows = build_mechanism_guidance(payload)["hypotheses"]
    assert rows[0]["id"] == "h2"
