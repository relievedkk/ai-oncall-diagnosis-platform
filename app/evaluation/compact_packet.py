"""Compact packet for the registered 36-case successor run.

It keeps every material reference required by server validation and removes only
non-material observations from the wire. The original packet builder remains
unchanged so old results stay reproducible.
"""

from __future__ import annotations

import hashlib

from langchain_core.utils.function_calling import convert_to_openai_tool

from app.agent.aiops.single_pass import SinglePassChoice
from app.core.single_pass import canonical
from app.evaluation.single_pass_hypotheses import localization_support_refs, supported_service
from app.evaluation.single_pass_packet import (
    OUTPUT_ALLOWANCE,
    SYSTEM_PROMPT,
    Packet,
    _share_values,
)


def compact_packet(evidence, hypotheses, *, max_bytes=16384, max_hypotheses=5):
    if not 0 < len(hypotheses) <= max_hypotheses:
        raise ValueError("invalid_hypothesis_budget")
    services = sorted({h.service for h in hypotheses})
    if len(services) > max_hypotheses or not set(services) <= set(evidence.services):
        raise ValueError("unknown_hypothesis_service")
    service_ids = {service: f"s{index + 1}" for index, service in enumerate(services)}
    facts = {fact.ref: fact for fact in evidence.facts}
    required = sorted(
        {
            ref
            for hypothesis in hypotheses
            for ref in (
                hypothesis.supporting_refs + hypothesis.opposing_refs + hypothesis.contrast_refs
            )
        }
        | {ref for service in services for ref in localization_support_refs(evidence, service)}
    )
    if not required or not set(required) <= facts.keys():
        raise ValueError("invalid_material_reference")
    ref_ids = {ref: f"e{index + 1}" for index, ref in enumerate(required)}
    # The server validator only needs the material references. Keep compact
    # scalar context for the model and remove repeated display-only summaries.
    drop = {
        "scales",
        "excerpt",
        "template",
        "before_samples",
        "after_samples",
        "scrape_seconds",
        "evaluation_step_seconds",
        "lookback_seconds",
        "interpretation",
        "onset_lower",
        "onset_upper",
    }
    compact_facts = {
        ref: {
            **fact.model_dump(),
            "data": {
                key: value
                for key, value in fact.data.items()
                if key not in drop and value is not None
            },
        }
        for ref, fact in facts.items()
        if ref in required
    }
    payload = {
        "revision": "single-pass-v5.1-r5-20261107",
        "window": evidence.window.model_dump(),
        "services": {
            service_ids[service]: {
                "name": service,
                "independently_supported": supported_service(evidence, service),
            }
            for service in services
        },
        "quality": {
            **evidence.quality,
            "sources": [
                fact.model_dump(exclude={"ref", "service"})
                for fact in evidence.facts
                if fact.family == "coverage"
            ],
        },
        "hypotheses": [
            {
                "id": f"h{index + 1}",
                "service": service_ids[hypothesis.service],
                "fault": hypothesis.fault,
                "support": [ref_ids[ref] for ref in hypothesis.supporting_refs],
                "opposition": [ref_ids[ref] for ref in hypothesis.opposing_refs],
                "contrast": [ref_ids[ref] for ref in hypothesis.contrast_refs],
                "gaps": list(hypothesis.gaps),
                "alternatives": list(hypothesis.alternatives),
                "eligible": hypothesis.eligible,
                "candidate_supported": hypothesis.candidate_supported,
                "retrieval_score": hypothesis.score,
            }
            for index, hypothesis in enumerate(hypotheses)
        ],
        "facts": {
            ref_ids[ref]: {
                "service": service_ids.get(compact_facts[ref]["service"]),
                "source": compact_facts[ref]["source"],
                "family": compact_facts[ref]["family"],
                "data": compact_facts[ref]["data"],
            }
            for ref in required
        },
        "packet_format": "successor-compact-v1",
    }
    payload["packet_id"] = hashlib.sha256(
        canonical([evidence.case_id, payload]).encode()
    ).hexdigest()[:24]
    encoded = {
        **payload,
        "facts": {},
        "fact_columns": {},
        "fact_record_fields": ["service", "source", "family", "columns", "values"],
    }
    fields_by_shape = {}
    for alias, fact in payload["facts"].items():
        fields = tuple(sorted(fact["data"]))
        schema = fields_by_shape.setdefault(fields, f"c{len(fields_by_shape) + 1}")
        encoded["fact_columns"][schema] = list(fields)
        encoded["facts"][alias] = [
            fact["service"],
            fact["source"],
            fact["family"],
            schema,
            [fact["data"][field] for field in fields],
        ]
    wire = _share_values(encoded)
    serialized = canonical(wire)
    envelope = {
        "model": "qwen-max",
        "temperature": 0,
        "stream": False,
        "max_completion_tokens": 384,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": serialized},
        ],
        "tools": [convert_to_openai_tool(SinglePassChoice)],
        "tool_choice": {"type": "function", "function": {"name": "SinglePassChoice"}},
        "parallel_tool_calls": False,
    }
    size = len(canonical(envelope).encode()) + OUTPUT_ALLOWANCE + 128
    if size > max_bytes:
        raise ValueError(f"successor_packet_budget:{size}")
    return Packet(
        evidence.case_id,
        serialized,
        hashlib.sha256(serialized.encode()).hexdigest(),
        size,
        tuple((service_ids[service], service) for service in services),
        tuple((ref_ids[ref], ref) for ref in required),
    )
