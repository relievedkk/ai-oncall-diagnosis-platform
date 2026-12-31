"""Provider-free replay and binding checks. No ground truth needed."""

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from app.core.single_pass import REVISION, canonical
from app.evaluation.paired_telemetry import CASE_IDS, decode_telemetry, telemetry_items
from app.evaluation.single_pass_packet import SYSTEM_PROMPT, Packet

SNAPSHOT = (
    Path(__file__).resolve().parents[1]
    / ".runtime/public-signals-v1/rcaeval-finalinstalled-df2fbd1/preflight.json"
)


def _item(*, eligible=True, supported=True, tentative=True):
    text = canonical(
        {
            "revision": REVISION,
            "packet_id": "unit",
            "services": {"s1": {"name": "billing", "independently_supported": supported}},
            "facts": {"e1": {"service": "s1"}},
            "hypotheses": [
                {
                    "id": "h1",
                    "service": "s1",
                    "fault": "cpu",
                    "support": ["e1"],
                    "opposition": [],
                    "contrast": [],
                    "gaps": ["missing_confirmation"] if not eligible else [],
                    "eligible": eligible,
                    "candidate_supported": tentative,
                }
            ],
        }
    )
    packet = Packet(
        "unit",
        text,
        hashlib.sha256(text.encode()).hexdigest(),
        len(text),
        (("s1", "billing"),),
        (("e1", "local-ref"),),
    )
    return {"id": "unit", "packet": packet}


def test_hash_before_decode_and_unknown_variant(tmp_path):
    bad = tmp_path / "preflight.json"
    bad.write_bytes(b"not the frozen file")
    with pytest.raises(ValueError, match="unexpected_frozen_preflight"):
        telemetry_items(bad, "before")
    with pytest.raises(ValueError, match="unknown_telemetry_variant"):
        telemetry_items(bad, "unknown")


def test_proposals_never_upgrade_candidate_or_confirmation_permissions():
    choice = {"decision": "candidate", "hypothesis_id": "h1"}
    for supported, tentative, eligible in [
        (False, True, True),
        (True, False, False),
        (True, True, False),
        (True, True, True),
    ]:
        result = decode_telemetry(
            _item(supported=supported, tentative=tentative, eligible=eligible), choice
        )
        assert (result["component"], result["mechanism"]) == ("billing", "cpu")
        assert result["confirmed"] is (eligible and supported)
        assert result["candidate_component"] == ("billing" if supported else None)
        assert result["candidate_mechanism"] == ("cpu" if supported and tentative else None)
        assert result["strict_component"] == ("billing" if result["confirmed"] else None)
        assert result["strict_mechanism"] == ("cpu" if result["confirmed"] else None)
    partial = decode_telemetry(_item(), {"decision": "service_only", "hypothesis_id": "h1"})
    assert (
        partial["component"] == "billing" and not partial["mechanism"] and not partial["confirmed"]
    )
    abstained = decode_telemetry(_item(), {"decision": "unknown", "hypothesis_id": None})
    assert not abstained["component"] and not abstained["mechanism"] and not abstained["confirmed"]


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        [],
        {"decision": "unknown"},
        {"decision": "candidate", "hypothesis_id": ["h1"]},
        {"decision": "service_only", "hypothesis_id": None},
        {"decision": "unknown", "hypothesis_id": "h1"},
        {"decision": "confirmed", "hypothesis_id": "h1"},
        {"decision": "candidate", "hypothesis_id": "h2"},
        {"decision": "candidate", "hypothesis_id": "h1", "confirmed": True},
    ],
)
def test_invalid_choice_is_an_execution_error(invalid):
    with pytest.raises(ValueError):
        decode_telemetry(_item(), invalid)


def test_no_cross_case_or_modified_packet():
    item = _item()
    choice = {"decision": "candidate", "hypothesis_id": "h1"}
    with pytest.raises(ValueError, match="binding"):
        decode_telemetry({**item, "id": "other"}, choice)
    with pytest.raises(ValueError, match="binding"):
        decode_telemetry({**item, "packet": replace(item["packet"], text="{}")}, choice)


@pytest.mark.skipif(not SNAPSHOT.is_file(), reason="local frozen telemetry snapshot unavailable")
def test_frozen_54_packets_and_all_choices_without_labels():
    before, after = (telemetry_items(SNAPSHOT, variant) for variant in ("before", "after"))
    assert tuple(x["id"] for x in before) == CASE_IDS
    for a, b in zip(before, after, strict=True):
        assert a["id"] == b["id"] and a["packet"] == b["packet"]
        assert a["messages"][0]["content"].startswith(SYSTEM_PROMPT)
        assert a["messages"][0] != b["messages"][0]
        assert a["messages"][1] == b["messages"][1]
        packet = a["packet"]
        body = a["messages"][1]["content"]
        assert packet.case_id not in body and packet.payload["packet_id"] not in body
        assert all(name not in body for _, name in packet.service_aliases)
        # References into shared_values remain compact until the normal decoder runs.
        wire = replace(packet, text=body).payload
        assert len(wire["facts"]) == len(packet.payload["facts"])
        assert all(wire["services"][k]["name"] == k for k in wire["services"])
        for h in packet.payload["hypotheses"]:
            choice = {"hypothesis_id": h["id"], "decision": "candidate"}
            prediction = decode_telemetry(a, choice)
            assert prediction == decode_telemetry(b, choice)
            service = packet.payload["services"][h["service"]]
            assert prediction["component"] == service["name"]
            assert prediction["mechanism"] == h["fault"]
            assert prediction["confirmed"] is (h["eligible"] and service["independently_supported"])
