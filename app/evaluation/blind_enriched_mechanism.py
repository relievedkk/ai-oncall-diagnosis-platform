"""Real model mechanism review with full service-local top-five candidates."""

from __future__ import annotations
import argparse, asyncio, hashlib, json, time
from pathlib import Path
from app.agent.aiops.single_pass import SinglePassChoice, _usage, render_report, validate_choice
from app.core.single_pass import canonical
from app.evaluation.blind_scorefirst import CASES, TASKS, write
from app.evaluation.blind_followup_score import RUN as SCORE_RUN
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity
from app.evaluation.single_pass_packet import Packet

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / ".runtime/diagnosis-blind-scorefirst-20261230"
GUARDED = ROOT / ".runtime/diagnosis-blind-service-heur-combined_guarded-20261230"
RUN = ROOT / ".runtime/diagnosis-blind-enriched-mechanism-20261230"
PROMPT = "The service is locked to {service}. Select the root-cause mechanism only from the listed hypotheses for this service. Compare direct changed resource evidence, persistence and opposition. Direct cpu, mem, disk, socket, loss or retransmission evidence outranks latency and request errors. Loss requires direct loss or retransmission. Return candidate with the exact listed hypothesis_id, or service_only with the exact id when mechanism evidence is insufficient. Never select another service. Return SinglePassChoice."


def base_packet(cid):
    v = read_json(SOURCE / f"{cid}-packet.json")
    return Packet(
        v["case_id"],
        v["text"],
        v["sha256"],
        v["transport_bytes"],
        tuple(map(tuple, v["service_aliases"])),
        tuple(map(tuple, v["ref_aliases"])),
    )


def local_packet(evidence, hs):
    from app.evaluation.compact_packet import compact_packet

    return compact_packet(evidence, hs, max_hypotheses=5)


def prepare():
    if RUN.exists():
        raise ValueError("exists")
    from app.evaluation.rcaeval import Pilot
    from app.evaluation.single_pass_hypotheses import collect_evidence, rank_hypotheses

    pilot = Pilot(TASKS)
    RUN.mkdir()
    (RUN / "packets").mkdir()
    for cid in CASES:
        p = base_packet(cid)
        service = read_json(GUARDED / f"after-{cid}.json").get("proposal", {}).get("service")
        evidence = collect_evidence(pilot.open(cid), telemetry_profile="rcaeval-re2")
        full = rank_hypotheses(evidence, limit=30)
        local = [h for h in full if h.service == service][:5]
        if local:
            lp = local_packet(evidence, local)
            write(
                RUN / f"{cid}-packet.json",
                {
                    "case_id": lp.case_id,
                    "text": lp.text,
                    "sha256": lp.sha256,
                    "transport_bytes": lp.transport_bytes,
                    "service_aliases": lp.service_aliases,
                    "ref_aliases": lp.ref_aliases,
                },
            )
        else:
            write(RUN / f"{cid}-packet.json", read_json(SOURCE / f"{cid}-packet.json"))
        print("prepared", cid, service, len(local), flush=True)
    src = read_json(SOURCE / "run.json")
    man = read_json(TASKS / "manifest.json")
    meta = {
        "schema_version": 1,
        "mode": "registered_holdout_enriched_service_local",
        "dataset_id": src["dataset_id"],
        "previous_run": str(SOURCE),
        "previous_run_sha256": file_sha(SOURCE / "run.json"),
        "tasks": str(TASKS),
        "manifest_sha256": file_sha(TASKS / "manifest.json"),
        "answers_sha256": man["answers_sha256"],
        "source_identity": source_identity(),
        "case_ids": list(CASES),
        "case_count": len(CASES),
        "packet_sha256": {cid: file_sha(RUN / f"{cid}-packet.json") for cid in CASES},
        "model_calls": 0,
        "protocol": {
            "revision": "enriched-service-local-v1",
            "service_source": str(GUARDED),
            "label_access": "post_freeze_scorer_only",
        },
    }
    meta["run_sha256"] = digest(meta)
    write(RUN / "run.json", meta)


async def invoke(model, p, service):
    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_core.utils.function_calling import convert_to_openai_tool

    messages = [
        SystemMessage(content=PROMPT.format(service=service)),
        HumanMessage(content=p.text),
        HumanMessage(content=f"服务已锁定为 {service}，只能在该服务候选中选择。"),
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


async def full():
    from app.core.llm_factory import llm_factory

    model = llm_factory.create_chat_model(model="qwen-max", temperature=0, streaming=False)
    meta = read_json(RUN / "run.json")
    results = {}
    for cid in CASES:
        p = base_packet(cid)
        lpv = read_json(RUN / f"{cid}-packet.json")
        lp = Packet(
            lpv["case_id"],
            lpv["text"],
            lpv["sha256"],
            lpv["transport_bytes"],
            tuple(map(tuple, lpv["service_aliases"])),
            tuple(map(tuple, lpv["ref_aliases"])),
        )
        service = read_json(GUARDED / f"after-{cid}.json").get("proposal", {}).get("service")
        started = time.monotonic()
        usage = {"total_tokens": 0, "observed": True}
        try:
            choice, usage = await invoke(model, lp, service)
            final = validate_choice(lp, choice)
            if choice.decision == "service_only" or final.get("service") is None:
                hs = lp.payload.get("hypotheses", [])
                best = max(hs, key=lambda h: float(h.get("retrieval_score") or 0))
                final = validate_choice(
                    lp,
                    SinglePassChoice(
                        hypothesis_id=best["id"],
                        decision="candidate",
                        reason="locked service local fallback",
                    ),
                )
            final.update(
                model_calls=2,
                new_model_calls=1,
                usage=usage,
                source_service=service,
                postprocess_policy="real_enriched_service_local",
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )
        except Exception as exc:
            final = read_json(GUARDED / f"after-{cid}.json")
            final.setdefault("gaps", []).append("enriched_" + type(exc).__name__)
        final.setdefault("reason", "enriched service local review")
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
    write(RUN / "complete.json", {"run_sha256": meta["run_sha256"], "results": results})


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=("prepare", "full"))
    a = ap.parse_args()
    prepare() if a.command == "prepare" else asyncio.run(full())
