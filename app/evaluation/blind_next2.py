"""Second prompt-only iteration on the same frozen independent holdout packets."""

from __future__ import annotations

import argparse
import asyncio
import shutil
from pathlib import Path

from app.evaluation.heldout_dataset import file_sha, read_json

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / ".runtime/diagnosis-blind-successor-20261230"
RUN = ROOT / ".runtime/diagnosis-blind-next2-20261230"
TASKS = ROOT / ".runtime/rcaeval/grouped-heldout-20261112/tasks"


def prepare():
    if RUN.exists():
        raise ValueError("next2_run_exists")
    source_run = read_json(SOURCE / "run.json")
    RUN.mkdir(parents=True)
    for cid in source_run["case_ids"]:
        shutil.copy2(SOURCE / f"{cid}-packet.json", RUN / f"{cid}-packet.json")
    import app.evaluation.blind_next as next_run

    next_run.RUN = RUN
    # Build a new manifest with the same case and packet hashes but a distinct
    # prompt hash, so journal and scorer bindings cannot collide.
    import hashlib

    from app.core.single_pass import REVISION
    from app.evaluation.blind_successor import AFTER_NEXT2, SYSTEM_PROMPT
    from app.evaluation.heldout_dataset import digest
    from app.evaluation.heldout_protocol import source_identity
    from app.evaluation.single_pass_storage import atomic_json_write

    manifest = read_json(TASKS / "manifest.json")
    run = {
        "schema_version": 1,
        "mode": "registered_holdout_next2_prompt",
        "dataset_id": source_run["dataset_id"],
        "previous_run": str(SOURCE),
        "previous_run_sha256": file_sha(SOURCE / "run.json"),
        "source_packet_sha256": source_run.get("run_sha256"),
        "tasks": str(TASKS),
        "manifest_sha256": file_sha(TASKS / "manifest.json"),
        "answers_sha256": manifest["answers_sha256"],
        "source_identity": source_identity(),
        "case_ids": source_run["case_ids"],
        "case_count": len(source_run["case_ids"]),
        "statuses": dict.fromkeys(source_run["case_ids"], "prepared"),
        "model_calls": 0,
        "packet_sha256": {
            cid: file_sha(RUN / f"{cid}-packet.json") for cid in source_run["case_ids"]
        },
        "intervention": [
            "service_preference",
            "direct_mechanism_hierarchy",
            "safe_invalid_choice_abstention",
        ],
        "protocol": {
            "revision": REVISION,
            "before_prompt_sha256": hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
            "after_prompt_sha256": hashlib.sha256(AFTER_NEXT2.encode()).hexdigest(),
            "temperature": 0,
            "max_tokens": 384,
            "max_attempts": 72,
        },
    }
    run["run_sha256"] = digest(run)
    atomic_json_write(RUN / "run.json", run)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("prepare", "smoke", "full"))
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    import app.evaluation.blind_successor as base

    base.RUN = RUN
    base.EXPERIMENT_PREFIX = "next2-v3"
    base.TOLERANT_DECODE = True
    base.AFTER = base.AFTER_NEXT2
    if args.command == "prepare":
        prepare()
    else:
        if not RUN.exists():
            raise ValueError("next2_run_not_prepared")
        asyncio.run(base.run(args.command, args.resume))


if __name__ == "__main__":
    main()
