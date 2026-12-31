"""Two-stage service localization then mechanism selection on frozen packets."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
from pathlib import Path

from app.core.single_pass import REVISION
from app.evaluation.blind_successor import CASES, MANIFEST_SHA, TASKS, write
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / ".runtime/diagnosis-blind-guided-scorefirst-v2-20261230"
RUN = ROOT / ".runtime/diagnosis-blind-two-stage-v1-20261230"

SERVICE_PROMPT = (
    " Diagnose the root-cause service only. Compare independently_supported service evidence, local "
    "resources, call direction, onset and peer contrast. Return service_only with the exact listed "
    "hypothesis_id for the best localized service. Return unknown with null hypothesis_id only when "
    "no service can be localized. Do not select a fault type in this stage."
)
MECHANISM_PROMPT = (
    " Select the fault mechanism only for the selected service below. Ignore hypotheses for all other "
    "services. Prefer direct_match=true and direct material evidence, then compare magnitude, onset, "
    "persistence and peer contrast. Latency and RPC wait support delay when resource signals are "
    "collateral. Do not infer loss from latency alone. Return candidate with the exact listed "
    "hypothesis_id for the selected service. If no mechanism is supported, use service_only with that "
    "service's exact hypothesis_id. Selected service is: "
)


def prepare() -> dict:
    if RUN.exists():
        raise ValueError("two_stage_exists")
    source = read_json(SOURCE / "run.json")
    RUN.mkdir(parents=True)
    for cid in CASES:
        import shutil

        shutil.copy2(SOURCE / f"{cid}-packet.json", RUN / f"{cid}-packet.json")
    manifest = read_json(TASKS / "manifest.json")
    run = {
        "schema_version": 1,
        "mode": "registered_holdout_two_stage",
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
            "service_prompt_sha256": hashlib.sha256(SERVICE_PROMPT.encode()).hexdigest(),
            "mechanism_prompt_sha256": hashlib.sha256(MECHANISM_PROMPT.encode()).hexdigest(),
            "stages": 2,
            "temperature": 0,
            "max_tokens": 384,
            "max_attempts": len(CASES) * 2,
        },
    }
    run["run_sha256"] = digest(run)
    write(RUN / "run.json", run)
    return run


def _usage_sum(a, b):
    ua, ub = a.get("usage", {}), b.get("usage", {})
    return {
        "input_tokens": (ua.get("input_tokens") or 0) + (ub.get("input_tokens") or 0),
        "output_tokens": (ua.get("output_tokens") or 0) + (ub.get("output_tokens") or 0),
        "total_tokens": (ua.get("total_tokens") or 0) + (ub.get("total_tokens") or 0),
        "observed": bool(ua.get("observed") and ub.get("observed")),
    }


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
    journal = AttemptJournal(Path.home() / ".oncall-evaluation/grouped-holdout/two-stage.sqlite")
    pilot = Pilot(TASKS)
    results = {}
    for cid in CASES:
        p = followup.packet(cid)
        context = followup._top_context(pilot.open(cid), p)
        followup.FOLLOWUP_PROMPT = followup.SYSTEM_PROMPT + SERVICE_PROMPT
        stage1 = await followup.call(
            p, model, journal, f"{meta['dataset_id']}:two-stage:service", context
        )
        selected = stage1.get("proposal", {}).get("service")
        followup.FOLLOWUP_PROMPT = (
            followup.SYSTEM_PROMPT + MECHANISM_PROMPT + str(selected or "unknown")
        )
        stage2 = await followup.call(
            p, model, journal, f"{meta['dataset_id']}:two-stage:mechanism", context
        )
        p2 = stage2.get("proposal", {})
        fault = (
            p2.get("fault", "unknown") if selected and p2.get("service") == selected else "unknown"
        )
        decision = (
            "candidate" if fault != "unknown" else ("service_only" if selected else "unknown")
        )
        combined = {
            "case_id": cid,
            "status": "candidate" if fault != "unknown" else "insufficient_evidence",
            "proposal": {
                "hypothesis_id": p2.get("hypothesis_id") if fault != "unknown" else None,
                "decision": decision,
                "service": selected,
                "fault": fault,
            },
            "service": selected,
            "fault": fault,
            "candidate_service": selected,
            "candidate_fault": fault,
            "confirmed": False,
            "service_certainty": "supported_localization" if selected else "unknown",
            "model_calls": 2,
            "new_model_calls": 2,
            "usage": _usage_sum(stage1, stage2),
            "stage1": {"status": stage1.get("status"), "proposal": stage1.get("proposal")},
            "stage2": {"status": stage2.get("status"), "proposal": stage2.get("proposal")},
            "context_source": stage2.get("context_source", "none"),
        }
        write(RUN / f"after-{cid}.json", combined)
        results[cid] = file_sha(RUN / f"after-{cid}.json")
        print(cid, combined["status"], selected, fault, flush=True)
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
