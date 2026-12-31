"""Real Qwen service-only localization followed by deterministic local mechanism selection."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import time
from pathlib import Path

from app.agent.aiops.single_pass import SinglePassChoice, _usage, render_report, validate_choice
from app.core.single_pass import canonical
from app.evaluation.blind_scorefirst import CASES, TASKS, write
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity
from app.evaluation.single_pass_packet import Packet

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / ".runtime/diagnosis-blind-scorefirst-20261230"
RUN = ROOT / ".runtime/diagnosis-blind-service-only-20261230"
PROMPT = (
    "Localize the root-cause service only. Compare all listed hypotheses by independently_supported "
    "markers, direct changed resources, call direction and supporting evidence. Ignore fault type "
    "and do not optimize for a mechanism. Return service_only with the exact listed hypothesis_id "
    "for the strongest root-cause service. Use unknown with null hypothesis_id only when no listed "
    "service is localized. Return SinglePassChoice."
)


def packet(cid):
    v = read_json(SOURCE / f"{cid}-packet.json")
    return Packet(
        v["case_id"],
        v["text"],
        v["sha256"],
        v["transport_bytes"],
        tuple(map(tuple, v["service_aliases"])),
        tuple(map(tuple, v["ref_aliases"])),
    )


def service_name(p, hid):
    for h in p.payload.get("hypotheses", []):
        if h.get("id") == hid:
            return p.payload.get("services", {}).get(h.get("service"), {}).get("name")
    return None


async def invoke(model, p):
    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_core.utils.function_calling import convert_to_openai_tool

    messages = [SystemMessage(content=PROMPT), HumanMessage(content=p.text)]
    transport = model._get_request_payload(
        messages,
        tools=[convert_to_openai_tool(SinglePassChoice)],
        tool_choice={"type": "function", "function": {"name": "SinglePassChoice"}},
        parallel_tool_calls=False,
    )
    if len(canonical(transport).encode()) + 2048 > 16384:
        raise ValueError("evidence_budget_exceeded")
    target = model.with_structured_output(
        SinglePassChoice, include_raw=True, method="function_calling"
    )
    async with asyncio.timeout(180):
        response = await target.ainvoke(messages)
    if response.get("parsing_error") is not None or response.get("parsed") is None:
        raise ValueError("schema_parse_failed")
    return SinglePassChoice.model_validate(response["parsed"]), _usage(response["raw"])


async def run():
    if RUN.exists():
        raise ValueError("service_only_exists")
    from app.core.llm_factory import llm_factory

    model = llm_factory.create_chat_model(model="qwen-max", temperature=0, streaming=False)
    RUN.mkdir(parents=True)
    results = {}
    for cid in CASES:
        p = packet(cid)
        write(RUN / f"{cid}-packet.json", read_json(SOURCE / f"{cid}-packet.json"))
        started = time.monotonic()
        try:
            choice, usage = await invoke(model, p)
            service = service_name(p, choice.hypothesis_id)
            candidates = [
                h
                for h in p.payload.get("hypotheses", [])
                if p.payload.get("services", {}).get(h.get("service"), {}).get("name") == service
            ]
            selected = (
                max(candidates, key=lambda h: float(h.get("retrieval_score") or 0))
                if candidates
                else None
            )
            if selected is None:
                final = {
                    "case_id": cid,
                    "status": "insufficient_evidence",
                    "service": service,
                    "fault": "unknown",
                    "proposal": {
                        "hypothesis_id": choice.hypothesis_id,
                        "decision": "service_only",
                        "service": service,
                        "fault": "unknown",
                    },
                    "confirmed": False,
                    "reason": "service localization returned no local candidate",
                    "gaps": ["service_local_candidate_missing"],
                }
            else:
                final = validate_choice(
                    p,
                    SinglePassChoice(
                        hypothesis_id=selected["id"],
                        decision="candidate",
                        reason="service-only model localization with highest local evidence",
                    ),
                )
                final["source_service_choice"] = choice.hypothesis_id
            final.update(
                model_calls=1,
                new_model_calls=1,
                usage=usage,
                context_source="none",
                elapsed_ms=round((time.monotonic() - started) * 1000),
                postprocess_policy="service_only_then_local_max",
            )
        except Exception as exc:
            final = {
                "case_id": cid,
                "status": "insufficient_evidence",
                "service": None,
                "fault": "unknown",
                "proposal": {
                    "hypothesis_id": None,
                    "decision": "unknown",
                    "service": None,
                    "fault": "unknown",
                },
                "confirmed": False,
                "reason": "service-only model call failed",
                "gaps": [type(exc).__name__],
                "model_calls": 1,
                "new_model_calls": 1,
                "usage": {"total_tokens": 0, "observed": True},
                "context_source": "none",
                "elapsed_ms": round((time.monotonic() - started) * 1000),
            }
        final["report"] = render_report(final)
        write(RUN / f"after-{cid}.json", final)
        results[cid] = file_sha(RUN / f"after-{cid}.json")
        print(
            cid,
            final.get("proposal", {}).get("service"),
            final.get("proposal", {}).get("fault"),
            flush=True,
        )
    source = read_json(SOURCE / "run.json")
    manifest = read_json(TASKS / "manifest.json")
    meta = {
        "schema_version": 1,
        "mode": "registered_holdout_service_only_real_model",
        "dataset_id": source["dataset_id"],
        "previous_run": str(SOURCE),
        "previous_run_sha256": file_sha(SOURCE / "run.json"),
        "tasks": str(TASKS),
        "manifest_sha256": file_sha(TASKS / "manifest.json"),
        "answers_sha256": manifest["answers_sha256"],
        "source_identity": source_identity(),
        "case_ids": list(CASES),
        "case_count": len(CASES),
        "packet_sha256": {cid: file_sha(RUN / f"{cid}-packet.json") for cid in CASES},
        "model_calls": len(CASES),
        "protocol": {
            "revision": "service-only-v1",
            "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(),
            "temperature": 0,
            "max_tokens": 384,
            "label_access": "post_freeze_scorer_only",
        },
    }
    meta["run_sha256"] = digest(meta)
    write(RUN / "run.json", meta)
    write(RUN / "complete.json", {"run_sha256": meta["run_sha256"], "results": results})


if __name__ == "__main__":
    asyncio.run(run())
