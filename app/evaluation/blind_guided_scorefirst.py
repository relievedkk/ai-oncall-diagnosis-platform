"""Prepare and run a guided score-first blind follow-up.

This is an opt-in experiment.  It rebuilds only the model-facing packets from
the registered tasks with the full score catalog, keeps five strongest entries,
and appends packet-local mechanism guidance.  The sealed answer file is never
opened by this runner.  Use ``blind_followup_score`` after completion.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
from pathlib import Path

from app.core.single_pass import REVISION
from app.evaluation.blind_successor import CASES, MANIFEST_SHA, OLD_SHA, TASKS, write
from app.evaluation.compact_packet import compact_packet
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity
from app.evaluation.service_first_candidates import score_first_hypotheses

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / ".runtime/diagnosis-blind-successor-20261230"
RUN = ROOT / ".runtime/diagnosis-blind-guided-scorefirst-v2-20261230"


def prepare() -> dict:
    if RUN.exists():
        raise ValueError("guided_scorefirst_exists")
    from app.evaluation.blind_followup import BUDGET_PROMPT, FOLLOWUP_PROMPT
    from app.evaluation.rcaeval import Pilot
    from app.evaluation.single_pass_hypotheses import collect_evidence, rank_hypotheses

    pilot = Pilot(TASKS)
    RUN.mkdir(parents=True)
    packet_hashes = {}
    for cid in CASES:
        evidence = collect_evidence(pilot.open(cid), telemetry_profile="rcaeval-re2")
        full = rank_hypotheses(evidence, limit=30)
        hypotheses = score_first_hypotheses(full, limit=5)
        # Keep the transport contract deterministic.  A few full catalogs
        # contain unusually wide reference sets, so progressively trim only
        # the lowest-ranked candidate when the fixed envelope rejects them.
        for candidate_limit in (5, 4, 3):
            try:
                p = compact_packet(evidence, hypotheses[:candidate_limit])
                break
            except ValueError as exc:
                if candidate_limit == 3 or not str(exc).startswith("successor_packet_budget:"):
                    raise
        write(
            RUN / f"{cid}-packet.json",
            {
                "case_id": p.case_id,
                "text": p.text,
                "sha256": p.sha256,
                "transport_bytes": p.transport_bytes,
                "service_aliases": p.service_aliases,
                "ref_aliases": p.ref_aliases,
            },
        )
        packet_hashes[cid] = p.sha256
    manifest = read_json(TASKS / "manifest.json")
    run = {
        "schema_version": 1,
        "mode": "registered_holdout_guided_scorefirst",
        "dataset_id": manifest["dataset_id"],
        "previous_run": str(SOURCE),
        "previous_run_sha256": OLD_SHA,
        "tasks": str(TASKS),
        "manifest_sha256": MANIFEST_SHA,
        "answers_sha256": manifest["answers_sha256"],
        "source_identity": source_identity(),
        "case_ids": list(CASES),
        "case_count": len(CASES),
        "packet_sha256": packet_hashes,
        "model_calls": 0,
        "protocol": {
            "revision": REVISION,
            "prompt_sha256": hashlib.sha256(FOLLOWUP_PROMPT.encode()).hexdigest(),
            "budget_prompt_sha256": hashlib.sha256(BUDGET_PROMPT.encode()).hexdigest(),
            "guidance": True,
            "guidance_revision": "mechanism-guidance-v1",
            "candidate_policy": "rank_hypotheses_limit_30_then_score_first_top5",
            "temperature": 0,
            "max_tokens": 384,
            "max_attempts": len(CASES),
        },
    }
    run["run_sha256"] = digest(run)
    write(RUN / "run.json", run)
    return run


async def run() -> None:
    import app.evaluation.blind_followup as followup
    import app.evaluation.blind_successor as successor
    from app.core.llm_factory import llm_factory
    from app.evaluation.rcaeval import Pilot
    from app.evaluation.single_pass_journal import AttemptJournal

    successor.RUN = RUN
    followup.RUN = RUN
    followup.USE_GUIDANCE = True
    meta = read_json(RUN / "run.json")
    model = llm_factory.create_chat_model(model="qwen-max", temperature=0, streaming=False)
    journal = AttemptJournal(
        Path.home() / ".oncall-evaluation/grouped-holdout/guided-scorefirst.sqlite"
    )
    pilot = Pilot(TASKS)
    experiment = f"{meta['dataset_id']}:guided-scorefirst:after"
    results = {}
    for cid in CASES:
        p = followup.packet(cid)
        context = followup._top_context(pilot.open(cid), p)
        result = await followup.call(p, model, journal, experiment, context)
        write(RUN / f"after-{cid}.json", result)
        results[cid] = file_sha(RUN / f"after-{cid}.json")
        print(cid, result.get("status"), result.get("failure_detail_code"), flush=True)
    write(RUN / "complete.json", {"run_sha256": meta["run_sha256"], "results": results})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("prepare", "full"))
    args = parser.parse_args()
    if args.command == "prepare":
        prepare()
    else:
        asyncio.run(run())


if __name__ == "__main__":
    main()
