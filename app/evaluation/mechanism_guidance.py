"""Packet-local evidence guidance for a two-stage blind diagnosis prompt.

The helper derives only from the model-facing packet.  It does not inspect
labels, incident names, or answer files.  Its output makes the distinction
between a direct mechanism signal and a latency/error proxy explicit so a
service-first model call can pass a small, deterministic summary to the
mechanism stage.
"""

from __future__ import annotations

from collections.abc import Mapping

DIRECT_FAMILIES = frozenset({"cpu", "mem", "disk", "socket", "loss"})


def _changed(fact: Mapping[str, object]) -> bool:
    data = fact.get("data")
    if isinstance(data, Mapping):
        return data.get("changed") is True
    values = fact.get("values")
    return isinstance(values, list) and len(values) > 2 and values[2] is True


def _family(fact: Mapping[str, object]) -> str | None:
    value = fact.get("family")
    return value if isinstance(value, str) else None


def _direct_families(payload: Mapping[str, object], hypothesis: Mapping[str, object]) -> tuple[str, ...]:
    facts = payload.get("facts", {})
    if not isinstance(facts, Mapping):
        return ()
    families = set()
    for ref in hypothesis.get("support", ()):
        fact = facts.get(ref)
        if not isinstance(fact, Mapping) or not _changed(fact):
            continue
        family = _family(fact)
        if family in DIRECT_FAMILIES:
            families.add(family)
    return tuple(sorted(families))


def build_mechanism_guidance(payload: Mapping[str, object]) -> dict[str, object]:
    """Build a compact, deterministic mechanism summary from a packet."""

    hypotheses = payload.get("hypotheses", ())
    services = payload.get("services", {})
    if not isinstance(hypotheses, list) or not isinstance(services, Mapping):
        raise ValueError("invalid_packet_shape")
    rows = []
    for hypothesis in hypotheses:
        if not isinstance(hypothesis, Mapping):
            raise ValueError("invalid_hypothesis_shape")
        service_id = hypothesis.get("service")
        service = services.get(service_id)
        if not isinstance(service, Mapping):
            raise ValueError("unknown_hypothesis_service")
        direct = _direct_families(payload, hypothesis)
        fault = hypothesis.get("fault")
        direct_match = isinstance(fault, str) and fault in direct
        rows.append(
            {
                "id": hypothesis.get("id"),
                "service": service.get("name"),
                "service_supported": bool(service.get("independently_supported")),
                "fault": fault,
                "retrieval_score": hypothesis.get("retrieval_score"),
                "direct_families": list(direct),
                "direct_match": direct_match,
                "indirect_loss": fault == "loss" and not direct_match,
            }
        )
    rows.sort(
        key=lambda row: (
            not row["service_supported"],
            not row["direct_match"],
            row["indirect_loss"],
            -(float(row["retrieval_score"]) if isinstance(row["retrieval_score"], (int, float)) else 0.0),
            str(row["id"]),
        )
    )
    return {"rules": ["direct_signal_before_indirect_proxy", "loss_requires_direct_signal"], "hypotheses": rows}
