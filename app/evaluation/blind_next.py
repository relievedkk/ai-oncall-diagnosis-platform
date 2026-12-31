"""Next paired blind run on the already frozen 36-case packets.

This run deliberately reuses the successor packets so the intervention is
limited to the service-first prompt, direct-mechanism hierarchy, and safe
decode fallback.  It never reads sealed answers and never changes the prior
run's artifacts.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
from pathlib import Path

from app.core.single_pass import REVISION
from app.evaluation.blind_successor import CASES
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity
from app.evaluation.single_pass_storage import atomic_json_write

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / ".runtime/diagnosis-blind-successor-20261230"
RUN = ROOT / ".runtime/diagnosis-blind-next-20261230"
TASKS = ROOT / ".runtime/rcaeval/grouped-heldout-20261112/tasks"


def prepare() -> dict:
    if RUN.exists():
        raise ValueError("next_run_exists")
    source_run = read_json(SOURCE / "run.json")
    if source_run.get("case_ids") != list(CASES):
        raise ValueError("source_case_set_changed")
    RUN.mkdir(parents=True)
    packet_shas = {}
    for cid in CASES:
        source = SOURCE / f"{cid}-packet.json"
        if not source.is_file():
            raise ValueError(f"missing_source_packet:{cid}")
        target = RUN / source.name
        shutil.copy2(source, target)
        packet_shas[cid] = file_sha(target)

    from app.evaluation.blind_successor import AFTER_NEXT, SYSTEM_PROMPT

    manifest = read_json(TASKS / "manifest.json")
    run = {
        "schema_version": 1,
        "mode": "registered_holdout_next_prompt",
        "dataset_id": source_run["dataset_id"],
        "previous_run": str(SOURCE),
        "previous_run_sha256": file_sha(SOURCE / "run.json"),
        "source_packet_sha256": source_run.get("run_sha256"),
        "tasks": str(TASKS),
        "manifest_sha256": file_sha(TASKS / "manifest.json"),
        "answers_sha256": manifest["answers_sha256"],
        "source_identity": source_identity(),
        "case_ids": list(CASES),
        "case_count": len(CASES),
        "statuses": dict.fromkeys(CASES, "prepared"),
        "model_calls": 0,
        "packet_sha256": packet_shas,
        "intervention": [
            "service_first_instruction",
            "direct_mechanism_hierarchy",
            "safe_invalid_choice_abstention",
        ],
        "protocol": {
            "revision": REVISION,
            "before_prompt_sha256": hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
            "after_prompt_sha256": hashlib.sha256(AFTER_NEXT.encode()).hexdigest(),
            "temperature": 0,
            "max_tokens": 384,
            "max_attempts": 72,
        },
    }
    run["run_sha256"] = digest(run)
    atomic_json_write(RUN / "run.json", run)
    return run


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("prepare", "smoke", "full"))
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    import app.evaluation.blind_successor as base

    base.RUN = RUN
    base.EXPERIMENT_PREFIX = "next-v3"
    base.TOLERANT_DECODE = True
    base.AFTER = base.AFTER_NEXT
    if args.command == "prepare":
        prepare()
    else:
        if not RUN.exists():
            raise ValueError("next_run_not_prepared")
        import asyncio

        asyncio.run(base.run(args.command, args.resume))


if __name__ == "__main__":
    main()
