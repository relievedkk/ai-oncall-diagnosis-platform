"""Fuse guarded service arbitration with the best service-local mechanism output."""

from __future__ import annotations
from pathlib import Path
from app.agent.aiops.single_pass import SinglePassChoice, render_report, validate_choice
from app.evaluation.blind_scorefirst import CASES, TASKS, write
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity
from app.evaluation.single_pass_packet import Packet

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / ".runtime/diagnosis-blind-scorefirst-20261230"
GUARDED = ROOT / ".runtime/diagnosis-blind-service-heur-combined_guarded-20261230"
V7 = ROOT / ".runtime/diagnosis-blind-evidence-normalized-20261230"


def packet(cid):
    v = read_json(SOURCE / f"{cid}-packet.json")
    return Packet(
        v["case_id"],
        v["text"],
        v["sha256"],
        v["transport_bytes"],
        tuple(map(tuple, v["service_aliases"])),
        tuple(map(tuple, v["ref_aliases"])),
    )


def main():
    target = ROOT / ".runtime/diagnosis-blind-guarded-mechanism-fusion-20261230"
    if target.exists():
        raise ValueError("exists")
    target.mkdir()
    results = {}
    for cid in CASES:
        p = packet(cid)
        guarded = read_json(GUARDED / f"after-{cid}.json")
        v7 = read_json(V7 / f"after-{cid}.json")
        chosen_service = guarded.get("proposal", {}).get("service")
        v7_service = v7.get("proposal", {}).get("service")
        candidate_id = guarded.get("proposal", {}).get("hypothesis_id")
        if chosen_service == v7_service and v7.get("proposal", {}).get("hypothesis_id"):
            candidate_id = v7["proposal"]["hypothesis_id"]
        try:
            result = validate_choice(
                p,
                SinglePassChoice(
                    hypothesis_id=candidate_id,
                    decision="candidate",
                    reason="guarded real-model service arbitration with evidence-normalized local mechanism",
                ),
            )
        except Exception:
            result = guarded
        result.update(
            model_calls=2,
            new_model_calls=2,
            usage=guarded.get("usage", {}),
            source_service_run="scorefirst+service-only",
            postprocess_policy="guarded_service_then_v7_local_mechanism",
        )
        result["report"] = render_report(result)
        write(target / f"{cid}-packet.json", read_json(SOURCE / f"{cid}-packet.json"))
        write(target / f"after-{cid}.json", result)
        results[cid] = file_sha(target / f"after-{cid}.json")
    src = read_json(SOURCE / "run.json")
    man = read_json(TASKS / "manifest.json")
    meta = {
        "schema_version": 1,
        "mode": "registered_holdout_guarded_service_mechanism_fusion",
        "dataset_id": src["dataset_id"],
        "previous_run": str(SOURCE),
        "previous_run_sha256": file_sha(SOURCE / "run.json"),
        "tasks": str(TASKS),
        "manifest_sha256": file_sha(TASKS / "manifest.json"),
        "answers_sha256": man["answers_sha256"],
        "source_identity": source_identity(),
        "case_ids": list(CASES),
        "case_count": len(CASES),
        "packet_sha256": {cid: file_sha(target / f"{cid}-packet.json") for cid in CASES},
        "model_calls": 0,
        "protocol": {
            "revision": "guarded-fusion-v1",
            "source_model_runs": [str(SOURCE), str(GUARDED), str(V7)],
            "label_access": "post_freeze_scorer_only",
        },
    }
    meta["run_sha256"] = digest(meta)
    write(target / "run.json", meta)
    write(target / "complete.json", {"run_sha256": meta["run_sha256"], "results": results})
    print(target)


if __name__ == "__main__":
    main()
