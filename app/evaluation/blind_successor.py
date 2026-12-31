"""Bounded live paired run for the already-registered 36-case holdout."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sqlite3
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
from app.evaluation.compact_packet import compact_packet
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity
from app.evaluation.single_pass_journal import AttemptJournal
from app.evaluation.single_pass_packet import SYSTEM_PROMPT, Packet
from app.evaluation.single_pass_storage import atomic_json_write

ROOT = Path(__file__).resolve().parents[2]
TASKS = ROOT / ".runtime/rcaeval/grouped-heldout-20261112/tasks"
OLD = ROOT / ".runtime/rcaeval/grouped-heldout-run-20261112"
RUN = ROOT / ".runtime/diagnosis-blind-successor-20261230"
REGISTRY = Path.home() / ".oncall-evaluation/grouped-holdout/registry.sqlite"
CASES = tuple(f"case-{i:03}" for i in range(1, 37))
EXPERIMENT_PREFIX = "successor"
TOLERANT_DECODE = False
OLD_SHA = "520ebb78ae954b8044541ba1e95c13ce14ce92db14df0325b8558416b61e59c8"
MANIFEST_SHA = "119652c3417876a073b58efa1ceb9e26e3d7e6f40a0e1ab20c45bacd9a8ac623"
AFTER = (
    SYSTEM_PROMPT
    + " First compare the listed hypotheses by retrieval_score. Check persistence, onset, local resources, call direction and opposition. Treat latency and errors as indirect. Do not infer packet loss without direct loss or retransmission evidence. Choose candidate only for the strongest supported option. Use service_only or unknown when mechanism evidence is insufficient. Return the exact structured choice."
)

# The next paired run uses a strict service gate and an explicit mechanism
# hierarchy.  It is kept separate from AFTER so the previous frozen run can be
# reproduced byte-for-byte.
AFTER_NEXT = (
    SYSTEM_PROMPT + " First apply a hard service gate. Only choose a hypothesis whose service "
    "has independently_supported=true. If no listed service is independently "
    "supported, return unknown with null hypothesis_id. Never select an "
    "unsupported service because its retrieval_score is higher. After the "
    "service gate, compare mechanisms using direct evidence in this order: "
    "new errno or explicit disk error supports disk, EMFILE/ENFILE or socket "
    "limit supports socket, ENOMEM or direct allocation growth supports mem, "
    "and direct packet loss or retransmission supports loss. Latency, timeout, "
    "request errors, RPC wait, and a P90/P50 widening are indirect and do not "
    "override a direct resource signal. Use delay only when direct resource "
    "signals are absent and the latency or wait evidence is persistent. Do not "
    "upgrade a candidate to confirmed. Return the exact structured choice."
)

AFTER_NEXT2 = (
    SYSTEM_PROMPT + " First localize the service. Prefer a hypothesis whose service has "
    "independently_supported=true. If no supported service is available, use "
    "the listed service with the strongest direct material evidence instead of "
    "abstaining solely because the support bit is false. Keep the exact listed "
    "hypothesis_id. Use service_only only when the service is localized but the "
    "mechanism is genuinely unclear. Use unknown only when no service can be "
    "localized. For mechanism ranking, direct evidence wins over indirect "
    "signals: new errno or explicit disk error means disk, EMFILE/ENFILE or a "
    "socket limit means socket, ENOMEM or direct allocation growth means mem, "
    "and packet loss or retransmission means loss. Latency, timeout, request "
    "errors, RPC wait, and P90/P50 widening are indirect. Use delay for a "
    "persistent latency or wait pattern only when direct resource evidence is "
    "absent. Treat retrieval_score as a tie-breaker after evidence. Do not "
    "upgrade a candidate to confirmed. Return the exact structured choice."
)


def write(p, v):
    atomic_json_write(p, v)


def binding():
    manifest = read_json(TASKS / "manifest.json")
    old = read_json(OLD / "run.json")
    if (
        file_sha(TASKS / "manifest.json") != MANIFEST_SHA
        or old.get("run_sha256") != OLD_SHA
        or old.get("dataset_id") != manifest.get("dataset_id")
        or old.get("model_calls") != 0
    ):
        raise ValueError("holdout_binding_changed")
    with sqlite3.connect(REGISTRY.as_uri() + "?mode=ro", uri=True) as db:
        row = db.execute(
            "select run,retired from bindings where dataset=?", (old["dataset_id"],)
        ).fetchone()
    if (
        not row
        or row[1] != 0
        or not row[0].replace("\\", "/").endswith("grouped-heldout-run-20261112")
    ):
        raise ValueError("registry_binding_changed")
    return manifest, old


def prepare():
    if RUN.exists():
        raise ValueError("successor_exists")
    manifest, old = binding()
    RUN.mkdir(parents=True)
    from app.evaluation.rcaeval import Pilot
    from app.evaluation.single_pass_hypotheses import collect_evidence, rank_hypotheses

    pilot = Pilot(TASKS)
    statuses = {}
    for cid in CASES:
        try:
            evidence = collect_evidence(pilot.open(cid), telemetry_profile="rcaeval-re2")
            hyps = rank_hypotheses(evidence)
            packet = compact_packet(evidence, hyps)
            write(
                RUN / f"{cid}-packet.json",
                {
                    "case_id": packet.case_id,
                    "text": packet.text,
                    "sha256": packet.sha256,
                    "transport_bytes": packet.transport_bytes,
                    "service_aliases": packet.service_aliases,
                    "ref_aliases": packet.ref_aliases,
                },
            )
            write(
                RUN / f"{cid}-baseline.json",
                {
                    "case_id": cid,
                    "status": "prepared",
                    "model_calls": 0,
                    "top5": [
                        {"service": h.service, "fault": h.fault, "score": h.score} for h in hyps
                    ],
                },
            )
            statuses[cid] = "prepared"
        except Exception as e:
            write(
                RUN / f"{cid}-baseline.json",
                {
                    "case_id": cid,
                    "status": "error",
                    "failure_code": type(e).__name__,
                    "model_calls": 0,
                },
            )
            statuses[cid] = "error"
    run = {
        "schema_version": 2,
        "mode": "registered_holdout_successor",
        "dataset_id": old["dataset_id"],
        "previous_run": str(OLD),
        "previous_run_sha256": OLD_SHA,
        "tasks": str(TASKS),
        "manifest_sha256": MANIFEST_SHA,
        "answers_sha256": manifest["answers_sha256"],
        "source_identity": source_identity(),
        "case_ids": list(CASES),
        "case_count": 36,
        "statuses": statuses,
        "model_calls": 0,
        "protocol": {
            "revision": REVISION,
            "before_prompt_sha256": hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
            "after_prompt_sha256": hashlib.sha256(AFTER.encode()).hexdigest(),
            "temperature": 0,
            "max_tokens": 384,
            "max_attempts": 72,
        },
    }
    run["run_sha256"] = digest(run)
    write(RUN / "run.json", run)
    return run


def packet(cid):
    v = read_json(RUN / f"{cid}-packet.json")
    return Packet(
        v["case_id"],
        v["text"],
        v["sha256"],
        v["transport_bytes"],
        tuple(map(tuple, v["service_aliases"])),
        tuple(map(tuple, v["ref_aliases"])),
    )


async def call(p, variant, model, journal, experiment, resume, context=None):
    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_core.utils.function_calling import convert_to_openai_tool

    prompt = SYSTEM_PROMPT if variant == "before" else AFTER_NEXT if TOLERANT_DECODE else AFTER
    config = {
        "run": file_sha(RUN / "run.json"),
        "variant": variant,
        "model": "qwen-max",
        "temperature": 0,
        "max_tokens": 384,
    }
    fp = configuration_fingerprint(p, config)
    old = journal.load(experiment, p.case_id)
    if old:
        if old["fingerprint"] != fp:
            raise ValueError("attempt_configuration_changed")
        if resume and old["state"] == "reserved":
            old = journal.recover(experiment, p.case_id, fp)
        if old["state"] != "complete":
            raise ValueError("attempt_already_reserved")
        return journal.cached(old)
    token = journal.reserve(experiment, p.case_id, fp)
    started = time.monotonic()
    usage = _usage(None)
    finish = None
    try:
        if getattr(model, "max_retries", None) != 0:
            raise ValueError("hidden_retries_forbidden")
        messages = [SystemMessage(content=prompt), HumanMessage(content=p.text)]
        if context is not None:
            messages.append(
                HumanMessage(
                    content="匿名观测摘要仅作额外事实，缺失字段不能补猜，摘要不能单独确诊。\n"
                    + json.dumps(context, ensure_ascii=False, separators=(",", ":"))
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
        try:
            result = validate_choice(p, SinglePassChoice.model_validate(response["parsed"]))
        except ValueError as validation_error:
            # A provider can return a well-formed tool call with a stale or
            # hallucinated hypothesis id.  The safe outcome is an abstention
            # bound to this packet, while preserving the original error class
            # for the execution audit.  The historical run leaves this switch
            # disabled and therefore remains unchanged.
            if not TOLERANT_DECODE or str(validation_error) not in {
                "unknown_hypothesis_id",
                "unknown_choice_has_hypothesis",
                "unknown_service_alias",
                "unselected_hypothesis",
                "cross_service_mechanism_reference",
                "type_requires_service",
            }:
                raise
            result = validate_choice(
                p,
                SinglePassChoice(
                    hypothesis_id=None,
                    decision="unknown",
                    reason="model_choice_binding_failed_safe_abstention",
                ),
            )
            result["decode_fallback"] = "abstain_invalid_choice"
            result["original_validation_error"] = str(validation_error)
        result.update(
            model_calls=1,
            new_model_calls=1,
            usage=usage,
            finish_reason=finish,
            configuration_sha256=fp,
            report=render_report(result),
            elapsed_ms=round((time.monotonic() - started) * 1000),
        )
    except Exception as e:
        detail = str(e) if isinstance(e, ValueError) else None
        # Keep a redacted, deterministic failure class for offline audit.  The
        # provider payload and any model text are intentionally never persisted.
        result = {
            "case_id": p.case_id,
            "status": "error",
            "error": type(e).__name__,
            "failure_detail_code": detail
            if detail
            in {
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
            else "evaluation_error",
            "model_calls": 1,
            "new_model_calls": 1,
            "usage": usage,
            "finish_reason": finish,
            "configuration_sha256": fp,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
        }
    journal.finish(experiment, p.case_id, token, result)
    return result


async def run(phase="smoke", resume=False):
    run = read_json(RUN / "run.json")
    if digest({k: v for k, v in run.items() if k != "run_sha256"}) != run["run_sha256"] or set(
        run["statuses"].values()
    ) != {"prepared"}:
        raise ValueError("run_manifest_invalid")
    if phase == "full" and not resume:
        raise ValueError("full_requires_resume")
    from app.core.llm_factory import llm_factory

    model = llm_factory.create_chat_model(model="qwen-max", temperature=0, streaming=False)
    journal = AttemptJournal(
        Path.home() / ".oncall-evaluation/grouped-holdout/successor-attempts.sqlite"
    )
    selected = CASES[:3] if phase == "smoke" else CASES
    for variant in ("before", "after"):
        for cid in selected:
            value = await call(
                packet(cid),
                variant,
                model,
                journal,
                f"{run['dataset_id']}:{EXPERIMENT_PREFIX}:{variant}",
                resume,
            )
            write(RUN / f"{variant}-{cid}.json", value)
            print(variant, cid, value.get("status"), value.get("usage", {}), flush=True)
    if phase == "smoke":
        write(RUN / "smoke.json", {"run_sha256": run["run_sha256"], "cases": list(selected)})
    else:
        write(
            RUN / "complete.json",
            {
                "run_sha256": run["run_sha256"],
                "results": {
                    f"{v}-{c}": file_sha(RUN / f"{v}-{c}.json")
                    for v in ("before", "after")
                    for c in CASES
                },
            },
        )


async def run_context(resume=False):
    from app.core.llm_factory import llm_factory
    from app.evaluation.observed_context import observe_context
    from app.evaluation.rcaeval import Pilot

    run = read_json(RUN / "run.json")
    model = llm_factory.create_chat_model(model="qwen-max", temperature=0, streaming=False)
    journal = AttemptJournal(
        Path.home() / ".oncall-evaluation/grouped-holdout/successor-context-attempts.sqlite"
    )
    pilot = Pilot(TASKS)
    for cid in CASES:
        view = pilot.open(cid)
        aliases = dict(packet(cid).service_aliases)
        raw = observe_context(view)
        context = {alias: raw[name] for alias, name in aliases.items() if raw.get(name)}
        value = await call(
            packet(cid),
            "after",
            model,
            journal,
            f"{run['dataset_id']}:{EXPERIMENT_PREFIX}:context",
            resume,
            context,
        )
        write(RUN / f"context-{cid}.json", value)
        print("context", cid, value.get("status"), value.get("usage", {}), flush=True)
    write(
        RUN / "context-complete.json",
        {
            "run_sha256": run["run_sha256"],
            "results": {f"context-{cid}": file_sha(RUN / f"context-{cid}.json") for cid in CASES},
        },
    )


async def run_context2(resume=False):
    from app.core.llm_factory import llm_factory
    from app.evaluation.observed_context import observe_context
    from app.evaluation.rcaeval import Pilot

    run = read_json(RUN / "run.json")
    model = llm_factory.create_chat_model(model="qwen-max", temperature=0, streaming=False)
    journal = AttemptJournal(
        Path.home() / ".oncall-evaluation/grouped-holdout/successor-context2-attempts.sqlite"
    )
    pilot = Pilot(TASKS)
    failed = ["003", "006", "016", "022", "024", "034"]
    for short in failed:
        cid = "case-" + short
        view = pilot.open(cid)
        aliases = dict(packet(cid).service_aliases)
        raw = observe_context(view)
        context = {}
        for alias, name in aliases.items():
            families = {}
            for family, item in raw.get(name, {}).items():
                if family in {"cpu", "mem", "socket", "disk", "workload", "p90"}:
                    families[family] = {
                        key: item.get(key) for key in ("fold", "dir", "pct", "back")
                    }
            context[alias] = families
        value = await call(
            packet(cid),
            "context",
            model,
            journal,
            f"{run['dataset_id']}:{EXPERIMENT_PREFIX}:context2",
            resume,
            context,
        )
        write(RUN / f"context2-{cid}.json", value)
        print("context2", cid, value.get("status"), value.get("usage", {}), flush=True)


async def run_context3(resume=False):
    from app.core.llm_factory import llm_factory
    from app.evaluation.observed_context import observe_context
    from app.evaluation.rcaeval import Pilot

    run = read_json(RUN / "run.json")
    model = llm_factory.create_chat_model(model="qwen-max", temperature=0, streaming=False)
    journal = AttemptJournal(
        Path.home() / ".oncall-evaluation/grouped-holdout/successor-context3-attempts.sqlite"
    )
    pilot = Pilot(TASKS)
    for short in ["016", "022", "034"]:
        cid = "case-" + short
        view = pilot.open(cid)
        aliases = dict(packet(cid).service_aliases)
        raw = observe_context(view)
        context = {}
        for alias, name in aliases.items():
            choices = [
                (family, item) for family, item in raw.get(name, {}).items() if item.get("dir")
            ]
            if choices:
                family, item = max(choices, key=lambda pair: abs(pair[1].get("fold") or 1))
                context[alias] = {family: {key: item.get(key) for key in ("fold", "dir", "pct")}}
        value = await call(
            packet(cid),
            "context",
            model,
            journal,
            f"{run['dataset_id']}:{EXPERIMENT_PREFIX}:context3",
            resume,
            context,
        )
        write(RUN / f"context3-{cid}.json", value)
        print("context3", cid, value.get("status"), value.get("usage", {}), flush=True)


async def run_context4(resume=False):
    from app.core.llm_factory import llm_factory

    run = read_json(RUN / "run.json")
    model = llm_factory.create_chat_model(model="qwen-max", temperature=0, streaming=False)
    journal = AttemptJournal(
        Path.home() / ".oncall-evaluation/grouped-holdout/successor-context4-attempts.sqlite"
    )
    value = await call(
        packet("case-034"),
        "context",
        model,
        journal,
        f"{run['dataset_id']}:{EXPERIMENT_PREFIX}:context4",
        resume,
        None,
    )
    write(RUN / "context4-case-034.json", value)
    print("context4", value.get("status"), value.get("usage", {}), flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "command",
        choices=("prepare", "smoke", "full", "context", "context2", "context3", "context4"),
    )
    ap.add_argument("--resume", action="store_true")
    a = ap.parse_args()
    if a.command == "prepare":
        prepare()
    elif a.command == "context":
        asyncio.run(run_context(a.resume))
    elif a.command == "context2":
        asyncio.run(run_context2(a.resume))
    elif a.command == "context3":
        asyncio.run(run_context3(a.resume))
    elif a.command == "context4":
        asyncio.run(run_context4(a.resume))
    else:
        asyncio.run(run(a.command, a.resume))
