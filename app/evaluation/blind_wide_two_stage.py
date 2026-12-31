"""Wide service-stage packets followed by service-local mechanism packets."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import time
from pathlib import Path

from app.agent.aiops.single_pass import SinglePassChoice, _usage, render_report, validate_choice
from app.core.single_pass import REVISION, canonical
from app.evaluation.blind_successor import CASES, MANIFEST_SHA, OLD_SHA, TASKS, write
from app.evaluation.compact_packet import compact_packet
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity
from app.evaluation.mechanism_guidance import build_mechanism_guidance
from app.evaluation.single_pass_packet import Packet

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / ".runtime/diagnosis-blind-scorefirst-20261230"
RUN = ROOT / ".runtime/diagnosis-blind-wide-two-stage-20261230"

SERVICE_PROMPT = (
    "This is the service localization stage. Select the root-cause service only. Compare every "
    "listed service using independently_supported markers, localization evidence and local change. "
    "Ignore fault type and do not let a mechanism score from another service override localization. "
    "Return service_only with the exact listed hypothesis_id for the best service. Use unknown with "
    "null hypothesis_id only when no service is localized. Return SinglePassChoice."
)
MECHANISM_PROMPT = (
    "This is the mechanism stage. The service is locked to {service}. Consider only hypotheses for "
    "that service. Direct changed cpu, mem, disk, socket, loss or retransmission evidence outranks "
    "latency, timeout, request errors, RPC wait and P90/P50 widening. Loss requires direct loss or "
    "retransmission. Use delay only when direct resource evidence is absent. Return candidate with "
    "the exact listed hypothesis_id, or service_only with the exact id when mechanism evidence is "
    "insufficient. Return SinglePassChoice."
)


def _packet(v):
    return Packet(
        v["case_id"],
        v["text"],
        v["sha256"],
        v["transport_bytes"],
        tuple(map(tuple, v["service_aliases"])),
        tuple(map(tuple, v["ref_aliases"])),
    )


def _write_packet(path, p):
    write(
        path,
        {
            "case_id": p.case_id,
            "text": p.text,
            "sha256": p.sha256,
            "transport_bytes": p.transport_bytes,
            "service_aliases": p.service_aliases,
            "ref_aliases": p.ref_aliases,
        },
    )


def _stripped(h):
    return h.model_copy(
        update={"opposing_refs": (), "contrast_refs": (), "gaps": (), "alternatives": ()}
    )


def prepare():
    if RUN.exists():
        raise ValueError("wide_two_stage_exists")
    source = read_json(SOURCE / "run.json")
    RUN.mkdir(parents=True)
    (RUN / "packets").mkdir()
    from app.evaluation.rcaeval import Pilot
    from app.evaluation.single_pass_hypotheses import collect_evidence, rank_hypotheses

    pilot = Pilot(TASKS)
    packet_hashes = {}
    service_counts = {}
    for cid in CASES:
        evidence = collect_evidence(pilot.open(cid), telemetry_profile="rcaeval-re2")
        full = rank_hypotheses(evidence, limit=30)
        best_by_service = {}
        for h in full:
            best_by_service.setdefault(h.service, h)
        leaders = sorted(best_by_service.values(), key=lambda h: (-h.score, h.service))
        service_packet = None
        chosen_count = None
        for count in (12, 11, 10, 9, 8, 7, 6, 5):
            chosen = [_stripped(h) for h in leaders[:count]]
            try:
                service_packet = compact_packet(evidence, chosen, max_hypotheses=count)
                chosen_count = count
                break
            except ValueError as exc:
                if not str(exc).startswith("successor_packet_budget:"):
                    raise
        if service_packet is None:
            raise ValueError(f"service_packet_budget:{cid}")
        _write_packet(RUN / f"{cid}-packet.json", service_packet)
        packet_hashes[cid] = service_packet.sha256
        service_counts[cid] = chosen_count
        mech_dir = RUN / "packets" / cid
        mech_dir.mkdir()
        for service in sorted(best_by_service):
            hs = [h for h in full if h.service == service]
            mech = None
            for limit in (len(hs), min(len(hs), 5), 4, 3):
                chosen = hs[:limit]
                try:
                    mech = compact_packet(evidence, chosen, max_hypotheses=max(limit, 5))
                    break
                except ValueError as exc:
                    if not str(exc).startswith("successor_packet_budget:"):
                        raise
            if mech is None:
                continue
            _write_packet(mech_dir / f"{service}.json", mech)
        print("prepared", cid, chosen_count, flush=True)
    manifest = read_json(TASKS / "manifest.json")
    run = {
        "schema_version": 1,
        "mode": "registered_holdout_wide_service_then_mechanism",
        "dataset_id": source["dataset_id"],
        "previous_run": str(SOURCE),
        "previous_run_sha256": file_sha(SOURCE / "run.json"),
        "tasks": str(TASKS),
        "manifest_sha256": MANIFEST_SHA,
        "answers_sha256": manifest["answers_sha256"],
        "source_identity": source_identity(),
        "case_ids": list(CASES),
        "case_count": len(CASES),
        "packet_sha256": packet_hashes,
        "service_candidate_counts": service_counts,
        "model_calls": 0,
        "protocol": {
            "revision": REVISION,
            "service_prompt_sha256": hashlib.sha256(SERVICE_PROMPT.encode()).hexdigest(),
            "mechanism_prompt_sha256": hashlib.sha256(MECHANISM_PROMPT.encode()).hexdigest(),
            "temperature": 0,
            "max_tokens": 384,
            "stages": 2,
        },
    }
    run["run_sha256"] = digest(run)
    write(RUN / "run.json", run)


async def _invoke(model, p, prompt, extras=()):
    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_core.utils.function_calling import convert_to_openai_tool

    messages = [SystemMessage(content=prompt), HumanMessage(content=p.text)]
    messages.extend(HumanMessage(content=e) for e in extras)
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


def _service_name(p, choice):
    for h in p.payload.get("hypotheses", []):
        if h.get("id") == choice.hypothesis_id:
            return p.payload.get("services", {}).get(h.get("service"), {}).get("name")
    return None


async def run():
    from app.core.llm_factory import llm_factory

    meta = read_json(RUN / "run.json")
    model = llm_factory.create_chat_model(model="qwen-max", temperature=0, streaming=False)
    results = {}
    for cid in CASES:
        started = time.monotonic()
        service_packet = _packet(read_json(RUN / f"{cid}-packet.json"))
        usage_total = 0
        errors = []
        try:
            first, usage = await _invoke(model, service_packet, SERVICE_PROMPT)
            usage_total += usage.get("total_tokens") or 0
            service = _service_name(service_packet, first)
        except Exception as exc:
            errors.append("service_" + type(exc).__name__)
            service = None
        final = None
        mechanism_packet = None
        if service:
            path = RUN / "packets" / cid / f"{service}.json"
            if path.exists():
                mechanism_packet = _packet(read_json(path))
        if mechanism_packet is not None:
            try:
                guidance = build_mechanism_guidance(mechanism_packet.payload)
                second, usage = await _invoke(
                    model,
                    mechanism_packet,
                    MECHANISM_PROMPT.format(service=service),
                    (
                        "服务已锁定，只能在该服务内选择。",
                        "机制摘要："
                        + json.dumps(guidance, ensure_ascii=False, separators=(",", ":")),
                    ),
                )
                usage_total += usage.get("total_tokens") or 0
                final = validate_choice(mechanism_packet, second)
            except Exception as exc:
                errors.append("mechanism_" + type(exc).__name__)
        if final is None:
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
                "gaps": ["wide_two_stage_safe_fallback"],
            }
        final.setdefault("reason", "两阶段评测未形成可验证的最终判断")
        final.setdefault("gaps", [])
        final.update(
            model_calls=2 if service else 1,
            new_model_calls=2 if service else 1,
            usage={"total_tokens": usage_total, "observed": True},
            stage_errors=errors,
            elapsed_ms=round((time.monotonic() - started) * 1000),
        )
        final["report"] = render_report(final)
        write(RUN / f"after-{cid}.json", final)
        results[cid] = file_sha(RUN / f"after-{cid}.json")
        print(cid, final.get("status"), service, errors, flush=True)
    write(RUN / "complete.json", {"run_sha256": meta["run_sha256"], "results": results})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("prepare", "full"))
    args = parser.parse_args()
    if args.command == "prepare":
        prepare()
    else:
        asyncio.run(run())
