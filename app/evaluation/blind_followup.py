"""Real-model follow-up on the frozen 36-case holdout.

This runner deliberately consumes only the already-registered evidence packets
and anonymous metric summaries.  It never opens the sealed answer file.  The
post-freeze scorer is the only component that reads labels to publish aggregate
metrics.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import time
from pathlib import Path

from app.agent.aiops.single_pass import (
    SinglePassChoice,
    _usage,
    configuration_fingerprint,
    render_report,
    validate_choice,
)
from app.core.single_pass import REVISION, canonical
from app.evaluation.blind_successor import (
    CASES,
    MANIFEST_SHA,
    OLD_SHA,
    TASKS,
    binding,
    packet,
    write,
)
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.mechanism_guidance import build_mechanism_guidance
from app.evaluation.observed_context import observe_context
from app.evaluation.single_pass_journal import AttemptJournal
from app.evaluation.single_pass_packet import SYSTEM_PROMPT

ROOT = Path(__file__).resolve().parents[2]
PROFILE = os.environ.get("BLIND_FOLLOWUP_PROFILE", "strict")
USE_GUIDANCE = os.environ.get("BLIND_FOLLOWUP_GUIDANCE", "0") == "1"
RUN = Path(
    os.environ.get(
        "BLIND_FOLLOWUP_RUN",
        str(ROOT / ".runtime/diagnosis-blind-followup-20261230"),
    )
)

# The model must localize first.  A mechanism ranking can never override an
# unsupported service, and service_only carries the exact hypothesis id that
# names the selected service.  This removes the ambiguous null-id response that
# caused three execution failures in the previous after run.
FOLLOWUP_PROMPT = (
    SYSTEM_PROMPT
    + " First establish the root-cause service using only independently_supported service evidence, "
    "local resources and call direction. Do not let a high mechanism retrieval score select a service "
    "that lacks independent localization support. Then assess the fault type. Use candidate only when "
    "the selected listed hypothesis has enough material support. If the service is supported but the "
    "fault is unresolved, use service_only with the exact listed hypothesis_id for that service. "
    "Use unknown with null hypothesis_id only when no service is supported. The anonymous observed "
    "summary is a tie-breaker and cannot create evidence or replace packet facts. Return the exact "
    "structured choice and keep the reason brief."
)
if PROFILE == "balanced":
    FOLLOWUP_PROMPT = (
        SYSTEM_PROMPT
        + " Compare the listed hypotheses by retrieval score, material support, opposition and "
        "call direction. Use the packet's independently_supported marker and localization facts to "
        "avoid a cross-service guess, while still selecting the strongest eligible mechanism for a "
        "supported service. Use candidate for that mechanism. If a service is supported but its type "
        "is unresolved, use service_only with the exact listed hypothesis_id for that service. Use "
        "unknown with null hypothesis_id only when no service is supported. The anonymous metric "
        "summary is a tie-breaker, never a replacement for packet evidence. Return a brief reason."
    )
# The largest packet is allowed to drop optional prose while retaining the
# exact same service-first contract.  This keeps the request within the fixed
# provider envelope without evicting evidence.
BUDGET_PROMPT = (
    "Diagnose once from the supplied telemetry. Select the root-cause service only when its listed "
    "service has independent localization support. Then select a fault only when the listed hypothesis "
    "has material support. Use candidate with an exact listed hypothesis_id, service_only with an exact "
    "listed hypothesis_id when the service is supported but type is uncertain, and unknown with null "
    "hypothesis_id when no service is supported. Do not infer loss from latency alone. Return a brief "
    "reason in SinglePassChoice."
)


def _top_context(view, p):
    """Return a bounded service-local metric summary, or no context if too large."""

    raw = observe_context(view)
    aliases = dict(p.service_aliases)
    result = {}
    for alias, service in aliases.items():
        families = raw.get(service) or {}
        choices = []
        for family, item in families.items():
            fold = item.get("fold")
            score = abs(float(fold) - 1.0) if isinstance(fold, (int, float)) else 0.0
            if item.get("new"):
                score += 1.0
            if item.get("back"):
                score += 0.25
            if item.get("dir"):
                score += 0.05
            if score:
                choices.append((score, family, item))
        if choices:
            if PROFILE == "balanced" and p.transport_bytes < 13500:
                selected = sorted(choices, reverse=True)[:4]
                result[alias] = {
                    family: {
                        "fold": item.get("fold"),
                        "dir": item.get("dir"),
                        "pct": item.get("pct"),
                        "new": bool(item.get("new")),
                        "back": bool(item.get("back")),
                    }
                    for _, family, item in selected
                }
            else:
                _, family, item = max(choices)
                result[alias] = {
                    "family": family,
                    "fold": item.get("fold"),
                    "dir": item.get("dir"),
                    "pct": item.get("pct"),
                    "new": bool(item.get("new")),
                    "back": bool(item.get("back")),
                }
    # The largest packet already consumes almost the complete provider envelope.
    # Omitting the optional summary is preferable to an unexecuted model call.
    return result if result and p.transport_bytes < 14500 else None


def prepare():
    if RUN.exists():
        raise ValueError("followup_exists")
    manifest, old = binding()
    RUN.mkdir(parents=True)
    packet_hashes = {cid: packet(cid).sha256 for cid in CASES}
    run = {
        "schema_version": 1,
        "mode": "registered_holdout_followup_after_context",
        "dataset_id": old["dataset_id"],
        "previous_run": str(ROOT / ".runtime/diagnosis-blind-successor-20261230"),
        "previous_run_sha256": OLD_SHA,
        "tasks": str(TASKS),
        "manifest_sha256": MANIFEST_SHA,
        "case_ids": list(CASES),
        "case_count": len(CASES),
        "packet_sha256": packet_hashes,
        "protocol": {
            "revision": REVISION,
            "prompt_sha256": hashlib.sha256(FOLLOWUP_PROMPT.encode()).hexdigest(),
            "budget_prompt_sha256": hashlib.sha256(BUDGET_PROMPT.encode()).hexdigest(),
            "guidance": USE_GUIDANCE,
            "guidance_revision": "mechanism-guidance-v1" if USE_GUIDANCE else None,
            "temperature": 0,
            "max_tokens": 384,
            "max_attempts": len(CASES),
            "context": "top_changed_family_per_service_bounded_or_none",
        },
    }
    run["run_sha256"] = digest(run)
    write(RUN / "run.json", run)
    return run


async def call(p, model, journal, experiment, context):
    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_core.utils.function_calling import convert_to_openai_tool

    prompt = BUDGET_PROMPT if not context and p.transport_bytes >= 14500 else FOLLOWUP_PROMPT
    config = {
        "run": file_sha(RUN / "run.json"),
        "variant": "followup_after_context",
        "model": "qwen-max",
        "temperature": 0,
        "max_tokens": 384,
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
    }
    fp = configuration_fingerprint(p, config)
    old = journal.load(experiment, p.case_id)
    if old:
        if old["fingerprint"] != fp:
            raise ValueError("attempt_configuration_changed")
        if old["state"] != "complete":
            raise ValueError("attempt_already_reserved")
        return journal.cached(old)
    token = journal.reserve(experiment, p.case_id, fp)
    started = time.monotonic()
    usage = _usage(None)
    finish = None
    context_source = "top_changed_family" if context else "none"
    try:
        if getattr(model, "max_retries", None) != 0:
            raise ValueError("hidden_retries_forbidden")
        messages = [SystemMessage(content=prompt), HumanMessage(content=p.text)]
        if context:
            messages.append(
                HumanMessage(
                    content=(
                        "匿名观测摘要仅作额外事实，缺失字段不能补猜，摘要不能单独确诊。"
                        + json.dumps(context, ensure_ascii=False, separators=(",", ":"))
                    )
                )
            )
        # Guidance is optional. Leave enough room for the context and tool
        # envelope so a large packet can still execute once without a budget
        # failure. The packet facts and direct candidate evidence remain intact.
        if USE_GUIDANCE and p.transport_bytes < 12000:
            messages.append(
                HumanMessage(
                    content=(
                        "模型内证据优先级摘要只用于排序，不能创造观测事实。优先选择 "
                        "service_supported=true 且 direct_match=true 的候选。loss 没有直接 "
                        "loss 事实时只能作为低优先级候选。\n"
                        + json.dumps(
                            build_mechanism_guidance(p.payload),
                            ensure_ascii=False,
                            separators=(",", ":"),
                        )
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
        raw = response["raw"]
        usage = _usage(raw)
        finish = (getattr(raw, "response_metadata", None) or {}).get("finish_reason")
        if response.get("parsing_error") is not None or response.get("parsed") is None:
            raise ValueError("schema_parse_failed")
        result = validate_choice(p, SinglePassChoice.model_validate(response["parsed"]))
        result.update(
            model_calls=1,
            new_model_calls=1,
            usage=usage,
            finish_reason=finish,
            configuration_sha256=fp,
            report=render_report(result),
            context_source=context_source,
            elapsed_ms=round((time.monotonic() - started) * 1000),
        )
    except Exception as exc:
        detail = str(exc) if isinstance(exc, ValueError) else None
        allowed = {
            "hidden_retries_forbidden",
            "evidence_budget_exceeded",
            "schema_parse_failed",
            "unknown_hypothesis_id",
            "unknown_choice_has_hypothesis",
            "missing_material_evidence",
            "unselected_hypothesis",
            "cross_service_mechanism_reference",
            "unknown_service_alias",
            "type_requires_service",
        }
        result = {
            "case_id": p.case_id,
            "status": "error",
            "error": type(exc).__name__,
            "failure_detail_code": detail if detail in allowed else "evaluation_error",
            "model_calls": 1,
            "new_model_calls": 1,
            "usage": usage,
            "finish_reason": finish,
            "configuration_sha256": fp,
            "context_source": context_source,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        }
    journal.finish(experiment, p.case_id, token, result)
    return result


async def run(resume=False):
    run_meta = read_json(RUN / "run.json")
    if digest({k: v for k, v in run_meta.items() if k != "run_sha256"}) != run_meta["run_sha256"]:
        raise ValueError("run_manifest_invalid")
    from app.core.llm_factory import llm_factory
    from app.evaluation.rcaeval import Pilot

    model = llm_factory.create_chat_model(model="qwen-max", temperature=0, streaming=False)
    journal = AttemptJournal(
        Path.home() / ".oncall-evaluation/grouped-holdout/followup-attempts.sqlite"
    )
    pilot = Pilot(TASKS)
    experiment = f"{run_meta['dataset_id']}:followup:{PROFILE}:after_context"
    results = {}
    for cid in CASES:
        p = packet(cid)
        context = _top_context(pilot.open(cid), p)
        result = await call(p, model, journal, experiment, context)
        write(RUN / f"after-{cid}.json", result)
        results[cid] = file_sha(RUN / f"after-{cid}.json")
        print(
            cid,
            result.get("status"),
            result.get("context_source"),
            result.get("failure_detail_code"),
            flush=True,
        )
    write(RUN / "complete.json", {"run_sha256": run_meta["run_sha256"], "results": results})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("prepare", "full"))
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.command == "prepare":
        prepare()
    else:
        asyncio.run(run(args.resume))
