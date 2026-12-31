"""Force candidate emission when packet-local direct evidence exists."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import shutil
from pathlib import Path

from app.core.single_pass import REVISION
from app.evaluation.blind_successor import CASES, MANIFEST_SHA, TASKS, write
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / ".runtime/diagnosis-blind-guided-scorefirst-v2-20261230"
RUN = ROOT / ".runtime/diagnosis-blind-guided-force-v1-20261230"
FORCE_PROMPT = (
    " First localize the service using independently_supported when available. "
    "If no supported service exists, choose the listed service with the strongest "
    "direct material evidence and keep its exact hypothesis_id. The packet-local "
    "guidance contains direct_match. When any candidate for the selected service "
    "has direct_match=true, return candidate with that exact hypothesis_id. Do not "
    "use service_only or unknown while a direct_match candidate is available. "
    "Use service_only only when the service is localized and every mechanism is "
    "indirect. Compare direct candidates by material support, magnitude, onset, "
    "persistence and peer contrast. Latency and RPC wait can support delay when "
    "resource signals are collateral. Do not infer loss from latency alone. "
    "Return the exact structured choice."
)


def prepare() -> dict:
    if RUN.exists():
        raise ValueError("guided_force_exists")
    source = read_json(SOURCE / "run.json")
    RUN.mkdir(parents=True)
    for cid in CASES:
        shutil.copy2(SOURCE / f"{cid}-packet.json", RUN / f"{cid}-packet.json")
    from app.evaluation.blind_followup import BUDGET_PROMPT, FOLLOWUP_PROMPT

    manifest = read_json(TASKS / "manifest.json")
    prompt = FOLLOWUP_PROMPT + FORCE_PROMPT
    run = {
        "schema_version": 1,
        "mode": "registered_holdout_guided_force",
        "dataset_id": manifest["dataset_id"],
        "previous_run": str(SOURCE),
        "previous_run_sha256": file_sha(SOURCE / "run.json"),
        "source_packet_run_sha256": source.get("run_sha256"),
        "tasks": str(TASKS),
        "manifest_sha256": MANIFEST_SHA,
        "answers_sha256": manifest["answers_sha256"],
        "source_identity": source_identity(),
        "case_ids": list(CASES),
        "case_count": len(CASES),
        "packet_sha256": {cid: file_sha(RUN / f"{cid}-packet.json") for cid in CASES},
        "model_calls": 0,
        "protocol": {
            "revision": REVISION,
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
            "budget_prompt_sha256": hashlib.sha256(BUDGET_PROMPT.encode()).hexdigest(),
            "guidance": True,
            "force_candidate": True,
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
    followup.FOLLOWUP_PROMPT = followup.FOLLOWUP_PROMPT + FORCE_PROMPT
    meta = read_json(RUN / "run.json")
    model = llm_factory.create_chat_model(model="qwen-max", temperature=0, streaming=False)
    journal = AttemptJournal(Path.home() / ".oncall-evaluation/grouped-holdout/guided-force.sqlite")
    pilot = Pilot(TASKS)
    experiment = f"{meta['dataset_id']}:guided-force:after"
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
