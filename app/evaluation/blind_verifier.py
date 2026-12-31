"""One-pass model verifier for score-first blind predictions."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from app.agent.aiops.single_pass import SinglePassChoice, _usage, render_report, validate_choice
from app.core.single_pass import REVISION, canonical
from app.evaluation.blind_scorefirst import CASES, RUN as SOURCE_RUN, TASKS, packet, write
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity
from app.evaluation.mechanism_guidance import build_mechanism_guidance
from app.evaluation.observed_context import observe_context

ROOT = Path(__file__).resolve().parents[2]
RUN = ROOT / ".runtime/diagnosis-blind-verifier-20261230"
PROMPT = (
    "Review a draft incident diagnosis using the supplied telemetry. First verify its root-cause "
    "service against independently_supported markers, localization references, local resource "
    "changes and call direction. Then verify the mechanism only within that service. Direct changed "
    "cpu, mem, disk, socket, packet-loss or retransmission evidence outranks latency, timeout, "
    "request errors, RPC wait and P90/P50 widening. Loss requires direct loss or retransmission. "
    "Correct the draft only when the packet contains stronger listed evidence. Keep the exact "
    "hypothesis_id. Use candidate for the strongest supported option, service_only when service is "
    "localized but mechanism is unclear, and unknown with null hypothesis_id when no service is "
    "localized. Return SinglePassChoice."
)


def _context(view, p):
    raw = observe_context(view)
    aliases = dict(p.service_aliases)
    result = {}
    for alias, service in aliases.items():
        families = raw.get(service) or {}
        changed = {}
        for family, item in families.items():
            if item.get("dir") or item.get("new"):
                changed[family] = {key: item.get(key) for key in ("fold", "dir", "pct", "new")}
        if changed:
            result[alias] = changed
    return result


async def _invoke(model, p, draft, context):
    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_core.utils.function_calling import convert_to_openai_tool

    messages = [SystemMessage(content=PROMPT), HumanMessage(content=p.text)]
    messages.append(
        HumanMessage(
            content="待复核草稿：" + json.dumps(draft, ensure_ascii=False, separators=(",", ":"))
        )
    )
    if p.transport_bytes < 12000:
        messages.append(
            HumanMessage(
                content="匿名摘要和机制排序仅作核对："
                + json.dumps(context, ensure_ascii=False, separators=(",", ":"))
                + json.dumps(
                    build_mechanism_guidance(p.payload), ensure_ascii=False, separators=(",", ":")
                )
            )
        )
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
    raw = response["raw"]
    return SinglePassChoice.model_validate(response["parsed"]), _usage(raw)


async def run():
    from app.core.llm_factory import llm_factory

    meta = read_json(RUN / "run.json")
    model = llm_factory.create_chat_model(model="qwen-max", temperature=0, streaming=False)
    from app.evaluation.rcaeval import Pilot

    pilot = Pilot(TASKS)
    results = {}
    for cid in CASES:
        p = packet(cid)
        draft = read_json(SOURCE_RUN / f"after-{cid}.json")
        context = _context(pilot.open(cid), p)
        try:
            choice, usage = await _invoke(model, p, draft.get("proposal", {}), context)
            final = validate_choice(p, choice)
            final.update(usage=usage, verifier_used=True, verifier_error=None)
        except Exception as exc:
            final = draft.copy()
            final["verifier_used"] = False
            final["verifier_error"] = type(exc).__name__
        final.update(model_calls=1, new_model_calls=1, report=render_report(final))
        write(RUN / f"after-{cid}.json", final)
        results[cid] = file_sha(RUN / f"after-{cid}.json")
        print(cid, final.get("status"), final.get("verifier_used"), flush=True)
    write(RUN / "complete.json", {"run_sha256": meta["run_sha256"], "results": results})


def prepare():
    if RUN.exists():
        raise ValueError("verifier_exists")
    source = read_json(SOURCE_RUN / "run.json")
    RUN.mkdir(parents=True)
    for cid in CASES:
        write(RUN / f"{cid}-packet.json", read_json(SOURCE_RUN / f"{cid}-packet.json"))
    manifest = read_json(TASKS / "manifest.json")
    run = {
        "schema_version": 1,
        "mode": "registered_holdout_verifier",
        "dataset_id": source["dataset_id"],
        "previous_run": str(SOURCE_RUN),
        "previous_run_sha256": file_sha(SOURCE_RUN / "run.json"),
        "tasks": str(TASKS),
        "manifest_sha256": file_sha(TASKS / "manifest.json"),
        "answers_sha256": manifest["answers_sha256"],
        "source_identity": source_identity(),
        "case_ids": list(CASES),
        "case_count": len(CASES),
        "packet_sha256": {cid: file_sha(RUN / f"{cid}-packet.json") for cid in CASES},
        "model_calls": 0,
        "protocol": {
            "revision": REVISION,
            "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(),
            "source_prediction_run": str(SOURCE_RUN),
            "temperature": 0,
            "max_tokens": 384,
        },
    }
    run["run_sha256"] = digest(run)
    write(RUN / "run.json", run)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("prepare", "full"))
    args = parser.parse_args()
    if args.command == "prepare":
        prepare()
    else:
        asyncio.run(run())
