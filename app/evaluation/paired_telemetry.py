"""Paired, label-free replay of the frozen RE2 telemetry packets.

The local Packet remains authoritative for routing and evidence validation.
Only messages are provider input. This module never opens an answer file.
"""

import hashlib
import json
from pathlib import Path

from app.agent.aiops.single_pass import SinglePassChoice, validate_choice
from app.core.single_pass import canonical
from app.evaluation.single_pass_packet import OUTPUT_ALLOWANCE, SYSTEM_PROMPT, Packet
from app.evaluation.single_pass_preflight import cached_packets

PREFLIGHT_SHA256 = "250eaba3edf630246b9e3a3e075166d6114c65d744e9f31f03ab0876ca036498"
TELEMETRY_SHA256 = "9060b135bf801df8c5b742c50bcbd496e0863bce635c6845cd862af931b3f34d"
CASE_IDS = tuple(f"case-{i:03}" for i in range(1, 55))
_FORMAT = (
    '\nJSON only. Omit reason. Exactly two keys: "hypothesis_id" (listed ID, null only for '
    'unknown) and "decision" (candidate, service_only or unknown).'
)
_COMPARISON = (
    "\nRank by retrieval_score: {order}. Start with the leader and override only for stronger "
    "local evidence or opposition. Check onset and persistence, distinguish caller wait from "
    "downstream latency, and treat missing traces as unknown. Choose candidate for a plausible "
    "mechanism, service_only when type lacks support, or unknown when no service is plausible."
)


def _packets(path: Path) -> dict[str, Packet]:
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != PREFLIGHT_SHA256:
        raise ValueError("unexpected_frozen_preflight")
    # The same file includes an unrelated development audit. Parse only the
    # telemetry section, after verifying the complete immutable file.
    _, sep, section = raw.partition(b'"telemetry_validation":')
    if not sep:
        raise ValueError("missing_telemetry_validation")
    validation, _ = json.JSONDecoder().raw_decode(section.decode("utf-8").lstrip())
    if (
        hashlib.sha256(canonical(validation).encode()).hexdigest() != TELEMETRY_SHA256
        or validation["passed"] is not True
        or validation["model_calls"] != 0
        or validation["case_count"] != len(CASE_IDS)
    ):
        raise ValueError("invalid_frozen_telemetry")
    return cached_packets(validation, CASE_IDS)


def _anonymous_wire(packet: Packet) -> str:
    """Keep compressed references intact. Replace service names and operation paths."""
    payload = packet.payload
    aliases = {name: alias for alias, name in packet.service_aliases}
    operations: dict[str, str] = {}
    for fact in payload["facts"].values():
        fields = payload["fact_columns"][fact["columns"]]
        for key, value in zip(fields, fact["values"], strict=True):
            if not isinstance(value, str) or not value:
                continue
            if key in ("caller", "callee"):
                aliases.setdefault(value, f"s{len(aliases) + 1}")
            elif key == "metric" and fact["service"] is None and "_" in value:
                # Non-candidate contrast services do not use the wire suffix codec.
                name, suffix = value.rsplit("_", 1)
                alias = aliases.setdefault(name, f"s{len(aliases) + 1}")
                operations[value] = f"{alias}_{suffix}"
            elif key == "operation":
                operations.setdefault(value, f"op{len(operations) + 1}")

    def replace(value):
        if isinstance(value, str):
            return aliases.get(value, operations.get(value, value))
        if isinstance(value, list):
            return [replace(x) for x in value]
        if isinstance(value, dict):
            return {k: replace(v) for k, v in value.items()}
        return value

    wire = replace(json.loads(packet.text))
    # A packet ID is local bookkeeping and should not identify repeated calls.
    wire.pop("packet_id")
    return canonical(wire)


def telemetry_items(path: Path, variant: str) -> list[dict]:
    if variant not in ("before", "after"):
        raise ValueError("unknown_telemetry_variant")
    packets = _packets(Path(path))
    items = []
    for case_id in CASE_IDS:
        packet = packets[case_id]
        prompt = SYSTEM_PROMPT
        if variant == "after":
            ranked = sorted(
                packet.payload["hypotheses"], key=lambda h: h["retrieval_score"], reverse=True
            )
            prompt += _COMPARISON.format(order=" > ".join(h["id"] for h in ranked))
        messages = [
            {"role": "system", "content": prompt + _FORMAT},
            {"role": "user", "content": _anonymous_wire(packet)},
        ]
        envelope = {
            "model": "qwen-max",
            "messages": messages,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "max_tokens": 128,
            "stream": False,
        }
        if len(canonical(envelope).encode()) + OUTPUT_ALLOWANCE + 128 > 16384:
            raise ValueError("evidence_budget_exceeded")
        items.append({"id": case_id, "messages": messages, "packet": packet})
    return items


def decode_telemetry(item: dict, parsed: dict) -> dict:
    """Separate proposed answers, evidence-qualified candidates and confirmations."""
    if not isinstance(parsed, dict) or set(parsed) != {"hypothesis_id", "decision"}:
        raise ValueError("invalid_telemetry_choice")
    packet = item.get("packet")
    if (
        not isinstance(packet, Packet)
        or item.get("id") != packet.case_id
        or hashlib.sha256(packet.text.encode()).hexdigest() != packet.sha256
    ):
        raise ValueError("invalid_telemetry_binding")
    if parsed.get("decision") == "service_only" and parsed.get("hypothesis_id") is None:
        raise ValueError("service_only_requires_hypothesis")
    choice = SinglePassChoice.model_validate(parsed, strict=True)
    result = validate_choice(packet, choice)
    proposal = result["proposal"]
    confirmed = result["confirmed"]
    return {
        "component": proposal["service"],
        "mechanism": proposal["fault"] if proposal["fault"] != "unknown" else None,
        "confirmed": confirmed,
        "decision": choice.decision,
        "candidate_component": result["service"],
        "candidate_mechanism": (
            result["candidate_fault"] if result["candidate_fault"] != "unknown" else None
        ),
        "strict_component": result["service"] if confirmed else None,
        "strict_mechanism": result["fault"] if confirmed else None,
        "downgrade_reasons": result["downgrade_reasons"],
    }
