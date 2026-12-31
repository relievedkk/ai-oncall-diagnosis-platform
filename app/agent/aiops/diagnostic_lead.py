"""Choose the next investigation with a bounded model vote. Never grant confirmation."""

from __future__ import annotations

import math


def investigation_lead(packet, *, service, fault, decision):
    """Combine available local observations with an already validated reviewer choice.

    Scores are retrieval units, not probabilities. A review can resolve close calls
    but cannot promote an unsupported type or authorize any operational action.
    Only an existing validated decision may supply a service or a mechanism.
    """
    facts = packet.payload
    services = facts["services"]
    options = facts["hypotheses"]
    if decision not in ("unknown", "service_only", "candidate"):
        raise ValueError("bad_review")
    if (service is None) != (decision == "unknown") or (fault is None) != (decision != "candidate"):
        raise ValueError("malformed_review")

    def agrees(h):
        return (
            decision != "unknown"
            and services[h["service"]]["name"] == service
            and (decision == "service_only" or h["fault"] == fault)
        )

    if decision != "unknown" and not any(map(agrees, options)):
        raise ValueError("review_outside_packet")
    ranked = []
    for h in options:
        score = h["retrieval_score"]
        if not math.isfinite(score):
            raise ValueError("nonfinite_score")
        if not h["support"] or not h.get("candidate_supported", h["eligible"]):
            continue
        if agrees(h):
            score += 0.5 if decision == "candidate" else 0.25
        ranked.append((score, h))
    if not ranked:
        return None
    ranked.sort(key=lambda pair: -pair[0])
    top = ranked[0][1]
    label = services[top["service"]]
    match = agrees(top)
    return {
        "hypothesis_id": top["id"],
        "service": label["name"],
        "fault": top["fault"],
        "status": "investigate_only",
        "review": (
            "abstained"
            if decision == "unknown"
            else "disagrees"
            if not match
            else "service_only"
            if decision == "service_only"
            else "agrees"
        ),
        "localized": bool(label["independently_supported"]),
        "support": list(top["support"]),
        "opposition": list(top["opposition"]),
        "contrast": list(top["contrast"]),
        "gaps": list(top["gaps"]),
    }
