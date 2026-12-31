"""Real Qwen mechanism review after locking the service from the score-first run."""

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
RUN = ROOT / ".runtime/diagnosis-blind-mechanism-locked-v3-20261230"
PROMPT = (
    "The root-cause service is locked to {service}. Select the fault mechanism only from hypotheses "
    "for that service. Direct changed cpu, mem, disk, socket, packet-loss or retransmission evidence "
    "outranks latency, timeout, request errors and P90/P50 widening. Loss requires direct loss or "
    "retransmission. Use delay only when direct resource evidence is absent. Return candidate with the "
    "exact listed hypothesis_id, or service_only with the exact id when mechanism evidence is not "
    "sufficient. Never select a hypothesis from another service. Return SinglePassChoice."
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


async def invoke(model, p, service):
    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_core.utils.function_calling import convert_to_openai_tool

    messages = [
        SystemMessage(content=PROMPT.format(service=service)),
        HumanMessage(content=p.text),
        HumanMessage(content=f"服务已锁定为 {service}，只能在该服务的候选中选择。"),
    ]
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
        raise ValueError("mechanism_locked_exists")
    from app.core.llm_factory import llm_factory

    model = llm_factory.create_chat_model(model="qwen-max", temperature=0, streaming=False)
    RUN.mkdir(parents=True)
    results = {}
    for cid in CASES:
        p = packet(cid)
        source_result = read_json(SOURCE / f"after-{cid}.json")
        service = source_result.get("proposal", {}).get("service")
        write(RUN / f"{cid}-packet.json", read_json(SOURCE / f"{cid}-packet.json"))
        started = time.monotonic()
        usage = {"total_tokens": 0, "observed": True}
        if not service:
            final = source_result
        else:
            payload = p.payload
            aliases = dict(p.service_aliases)
            alias = next((a for a, name in aliases.items() if name == service), None)
            local_hypotheses = [
                h for h in payload.get("hypotheses", []) if h.get("service") == alias
            ]
            if not local_hypotheses:
                final = source_result
            else:
                local_payload = dict(payload)
                local_payload["hypotheses"] = local_hypotheses
                # p.payload has already expanded record rows. Remove the row
                # schemas before serializing the service-local packet so the
                # second Packet parser does not reinterpret dictionaries as rows.
                local_payload.pop("hypothesis_record_fields", None)
                local_payload.pop("fact_record_fields", None)
                local_packet = Packet(
                    p.case_id,
                    json.dumps(local_payload, ensure_ascii=False, separators=(",", ":")),
                    p.sha256,
                    p.transport_bytes,
                    p.service_aliases,
                    p.ref_aliases,
                )
                try:
                    choice, usage = await invoke(model, local_packet, service)
                    if choice.hypothesis_id is None or choice.decision == "unknown":
                        final = source_result
                    elif choice.decision == "service_only":
                        # The service is already locked. Preserve it and use the
                        # strongest local candidate when the model abstains only
                        # on mechanism type.
                        fallback = max(
                            local_hypotheses, key=lambda h: float(h.get("retrieval_score") or 0)
                        )
                        final = validate_choice(
                            p,
                            SinglePassChoice(
                                hypothesis_id=fallback["id"],
                                decision="candidate",
                                reason="locked service with local mechanism fallback",
                            ),
                        )
                    else:
                        final = validate_choice(p, choice)
                    final.update(
                        model_calls=2,
                        new_model_calls=1,
                        usage=usage,
                        source_service=service,
                        context_source="scorefirst_service_lock",
                        elapsed_ms=round((time.monotonic() - started) * 1000),
                        postprocess_policy="real_locked_mechanism_review",
                    )
                except Exception as exc:
                    final = source_result
                    final.setdefault("gaps", []).append("mechanism_locked_" + type(exc).__name__)
        final.setdefault("reason", "locked mechanism review")
        final.setdefault("gaps", [])
        final["report"] = render_report(final)
        write(RUN / f"after-{cid}.json", final)
        results[cid] = file_sha(RUN / f"after-{cid}.json")
        print(
            cid,
            final.get("proposal", {}).get("service"),
            final.get("proposal", {}).get("fault"),
            flush=True,
        )
    src = read_json(SOURCE / "run.json")
    manifest = read_json(TASKS / "manifest.json")
    meta = {
        "schema_version": 1,
        "mode": "registered_holdout_real_locked_mechanism",
        "dataset_id": src["dataset_id"],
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
            "revision": "mechanism-locked-v1",
            "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(),
            "source_model_run": str(SOURCE),
            "temperature": 0,
            "max_tokens": 384,
            "label_access": "post_freeze_scorer_only",
        },
    }
    meta["run_sha256"] = digest(meta)
    write(RUN / "run.json", meta)
    write(RUN / "complete.json", {"run_sha256": meta["run_sha256"], "results": results})


if __name__ == "__main__":
    argparse.ArgumentParser().parse_args()
    asyncio.run(run())
