"""Bounded paired measurement of two frozen policies. No answer reader or deployment writes."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path

from app.evaluation.field import strict_loads
from app.evaluation.paired_public import decode_public, prepare, public_items
from oncall_ops.public_candidate import digest

ROOT = Path(__file__).resolve().parents[2]
PREFLIGHT = ROOT / ".runtime/public-signals-v1/rcaeval-finalinstalled-df2fbd1/preflight.json"
VARIANTS = ("before", "after")
SIZES = {"public": 34, "telemetry": 54}
OUTPUT_LIMIT = 128
ENHANCED_OUTPUT_LIMIT = 192
TIMEOUT = 75


def write_once(path, obj):
    with path.open("x", encoding="utf8") as f:
        json.dump(obj, f, ensure_ascii=False, allow_nan=False, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inputs(folder, dataset, abstention=False, enhanced=False):
    if dataset == "public":
        return {
            v: public_items(
                folder / "public-input",
                v,
                abstention=abstention or enhanced,
                enhanced=enhanced,
            )
            for v in VARIANTS
        }, decode_public
    from app.evaluation.paired_telemetry import decode_telemetry, telemetry_items

    return {v: telemetry_items(PREFLIGHT, v) for v in VARIANTS}, decode_telemetry


def protocol(dataset, items, model, abstention=False, enhanced=False):
    ids = [item["id"] for item in items["before"]]
    if (
        len(set(ids)) != SIZES[dataset]
        or len(ids) != len(set(ids))
        or any([item["id"] for item in items[v]] != ids for v in VARIANTS)
        or not all(re.fullmatch(r"[0-9a-z-]{1,32}", key) for key in ids)
    ):
        raise ValueError("Paired case list mismatch")
    sources = [
        Path(__file__),
        Path(__file__).with_name("paired_" + dataset + ".py"),
        ROOT / "app/core/llm_factory.py",
        ROOT / "app/core/data_safety.py",
    ]
    if dataset == "telemetry":
        sources.extend(
            [ROOT / "app/agent/aiops/single_pass.py", ROOT / "app/evaluation/single_pass_packet.py"]
        )
    else:
        sources.extend(
            [
                ROOT / "oncall_ops/public_candidate.py",
                ROOT / "app/evaluation/evidence_gate.py",
            ]
        )
    return {
        "version": 3 if enhanced else (2 if abstention else 1),
        "dataset": dataset,
        "model": model,
        "temperature": 0,
        "output_limit": ENHANCED_OUTPUT_LIMIT if enhanced else OUTPUT_LIMIT,
        "timeout": TIMEOUT,
        "max_attempts": len(ids) * 2,
        "ids": ids,
        "input_hashes": {
            v: {item["id"]: digest(item["messages"]) for item in items[v]} for v in VARIANTS
        },
        "contracts": {path.name: file_hash(path) for path in sources},
        "denominator": len(ids),
        "targets": [0.9, 0.85, 0.8, 0.05, 0.99],
        "forced_choices_are_not_confirmations": True,
        "abstention_enabled": bool(abstention or enhanced),
        "enhanced_enabled": bool(enhanced),
        "two_stage_diagnosis": "structured_single_call" if enhanced else None,
        "evidence_gate": "selective-v1" if enhanced else None,
        "evidence_version": "public-observed-evidence-v1" if abstention and dataset == "public" else None,
    }


async def predict(client, item, decode, output_limit=OUTPUT_LIMIT):
    start = time.monotonic()
    detail = {
        "state": "failed",
        "input_digest": digest(item["messages"]),
        "id": item["id"],
        "started": datetime.now(UTC).isoformat(),
        "input_tokens": None,
        "output_tokens": None,
    }
    try:
        async with asyncio.timeout(TIMEOUT):
            out = await client.ainvoke(
                item["messages"], max_tokens=output_limit, response_format={"type": "json_object"}
            )
        usage = out.usage_metadata or {}
        info = out.response_metadata
        detail.update(
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            provider_model=info.get("model_name"),
            finish=info.get("finish_reason"),
            response_digest=digest(out.content),
        )
        if info.get("finish_reason") != "stop" or not isinstance(out.content, str):
            raise ValueError("Incomplete response")
        prediction = decode(item, strict_loads(out.content))
        detail.update(state="ok", prediction=prediction)
    except Exception as exc:
        detail["error_type"] = type(exc).__name__
    detail["duration_ms"] = round((time.monotonic() - start) * 1000)
    return detail


def directory(run):
    if not re.fullmatch("[a-z0-9-]{1,60}", run):
        raise ValueError("Invalid run name")
    return ROOT / ".runtime" / run


async def run_live(folder, dataset, phase, abstention=False, enhanced=False):
    from app.agent.aiops.runtime import DiagnosisRuntime, diagnosis_runtime
    from app.config import config
    from app.core.llm_factory import llm_factory

    if not config.dashscope_api_key or config.dashscope_model != "qwen-max":
        raise ValueError("Requires the configured qwen-max provider")
    if enhanced and dataset != "public":
        raise ValueError("Enhanced protocol is currently limited to the public benchmark")
    items, decode = inputs(folder, dataset, abstention=abstention, enhanced=enhanced)
    plan = protocol(
        dataset,
        items,
        config.dashscope_model,
        abstention=abstention,
        enhanced=enhanced,
    )
    base = folder / dataset
    planfile = base / "frozen.json"
    if phase == "smoke" and not base.exists():
        base.mkdir()
        write_once(planfile, plan)
    if strict_loads(planfile.read_bytes()) != plan:
        raise ValueError("Experiment has changed")
    model = llm_factory.create_chat_model(temperature=0, streaming=False)
    lock = asyncio.Semaphore(min(3, config.chat_max_concurrent))

    async def once(v, item):
        key = item["id"]
        target = base / f"{v}-{key}.json"
        if target.exists():
            saved = strict_loads(target.read_bytes())
            if saved["input_digest"] != digest(item["messages"]) or saved["id"] != key:
                raise ValueError("Mismatched prediction")
            return saved
        async with lock:
            # Exclusive reservation survives crashes. Never charge twice on ambiguous results.
            write_once(
                target.with_suffix(".attempt"), {"protocol": digest(plan), "variant": v, "id": key}
            )
            detail = await predict(model, item, decode, plan["output_limit"])
            detail.update(variant=v, protocol=digest(plan))
            write_once(target, detail)
            print(
                dataset,
                v,
                key[:10],
                detail["state"],
                detail.get("error_type", ""),
                detail["duration_ms"],
                detail["input_tokens"],
                detail["output_tokens"],
                flush=True,
            )
            return detail

    with diagnosis_runtime(DiagnosisRuntime(context="evaluation")):
        for v in VARIANTS:
            if phase != "smoke" and not (base / f"{v}-{plan['ids'][0]}.json").exists():
                raise ValueError("Run a paired smoke test first")
            first = await once(v, items[v][0])
            if (
                first["state"] != "ok"
                or first["provider_model"] != plan["model"]
                or not first["input_tokens"]
            ):
                raise ValueError("Smoke response failed model, protocol or metering checks")
        if phase == "smoke":
            return
        for v in VARIANTS:
            for i in range(1, len(items[v]), 3):
                group = await asyncio.gather(*(once(v, item) for item in items[v][i : i + 3]))
                if len(group) == 3 and all(r["state"] != "ok" for r in group):
                    raise RuntimeError("Batch stopped after three failures")
        frozen = {
            f"{v}-{key}": file_hash(base / f"{v}-{key}.json")
            for v in VARIANTS
            for key in plan["ids"]
        }
        if not (base / "complete.json").exists():
            write_once(base / "complete.json", {"protocol": digest(plan), "results": frozen})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=["prepare", "smoke", "full"])
    parser.add_argument("--run", required=True)
    parser.add_argument("--dataset", choices=list(SIZES), default="public")
    parser.add_argument("--allow-live", action="store_true")
    parser.add_argument(
        "--abstention",
        action="store_true",
        help="public dataset only: enable confidence and safe abstention protocol",
    )
    parser.add_argument(
        "--enhanced",
        action="store_true",
        help="public dataset only: enable evidence gate, staged confidence and consensus review",
    )
    args = parser.parse_args()
    folder = directory(args.run)
    if args.phase == "prepare":
        prepare(folder / "public-input")
        return
    if not args.allow_live:
        parser.error("Paid requests require --allow-live")
    asyncio.run(
        run_live(
            folder,
            args.dataset,
            args.phase,
            abstention=args.abstention or args.enhanced,
            enhanced=args.enhanced,
        )
    )


if __name__ == "__main__":
    main()
