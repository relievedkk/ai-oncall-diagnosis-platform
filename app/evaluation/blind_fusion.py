"""Deterministic post-model fusion of two blinded strategy outputs.

The selector reads only frozen packets and already completed model responses.
It never reads sealed answers.  A new score run is still required before this
strategy can be promoted to the dashboard.
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

from app.core.single_pass import REVISION
from app.evaluation.blind_successor import CASES, MANIFEST_SHA, TASKS, write
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity
from app.evaluation.mechanism_guidance import build_mechanism_guidance

ROOT = Path(__file__).resolve().parents[2]
V2 = ROOT / ".runtime/diagnosis-blind-guided-scorefirst-v2-20261230"
CONTEXT = ROOT / ".runtime/diagnosis-blind-successor-20261230"
RUN = ROOT / ".runtime/diagnosis-blind-fusion-v1-20261230"


def _packet_payload(cid: str):
    from app.evaluation.single_pass_packet import Packet

    v = read_json(V2 / f"{cid}-packet.json")
    p = Packet(
        v["case_id"],
        v["text"],
        v["sha256"],
        v["transport_bytes"],
        tuple(map(tuple, v["service_aliases"])),
        tuple(map(tuple, v["ref_aliases"])),
    )
    return p.payload


def _direct(payload, service, fault) -> bool:
    for row in build_mechanism_guidance(payload)["hypotheses"]:
        if row["service"] == service and row["fault"] == fault:
            return bool(row["direct_match"])
    return False


def _supported(payload, service) -> bool:
    return any(
        item.get("name") == service and bool(item.get("independently_supported"))
        for item in payload.get("services", {}).values()
    )


def _prediction(path: Path, cid: str):
    if path == CONTEXT:
        for name in (
            f"context-{cid}.json",
            f"context2-{cid}.json",
            f"context3-{cid}.json",
            f"context4-{cid}.json",
        ):
            candidate = path / name
            if candidate.exists():
                value = read_json(candidate)
                if value.get("status") != "error":
                    return value
        raise ValueError(f"context_missing:{cid}")
    return read_json(path / f"after-{cid}.json")


def prepare() -> dict:
    if RUN.exists():
        raise ValueError("fusion_exists")
    manifest = read_json(TASKS / "manifest.json")
    RUN.mkdir(parents=True)
    for cid in CASES:
        shutil.copy2(V2 / f"{cid}-packet.json", RUN / f"{cid}-packet.json")
    run = {
        "schema_version": 1,
        "mode": "registered_holdout_model_fusion",
        "dataset_id": manifest["dataset_id"],
        "previous_run": str(V2),
        "previous_run_sha256": file_sha(V2 / "run.json"),
        "context_run": str(CONTEXT),
        "tasks": str(TASKS),
        "manifest_sha256": MANIFEST_SHA,
        "answers_sha256": manifest["answers_sha256"],
        "source_identity": source_identity(),
        "case_ids": list(CASES),
        "case_count": len(CASES),
        "packet_sha256": {cid: file_sha(RUN / f"{cid}-packet.json") for cid in CASES},
        "model_calls": 0,
        "selection_policy": "supported_then_direct_match_then_supported_status_then_guided",
        "source_prediction_runs": {
            "guided_scorefirst": file_sha(V2 / "run.json"),
            "observed_context": file_sha(CONTEXT / "run.json"),
        },
        "protocol": {"revision": REVISION, "post_model_fusion": True},
    }
    run["run_sha256"] = digest(run)
    write(RUN / "run.json", run)
    return run


def fuse() -> None:
    meta = read_json(RUN / "run.json")
    results = {}
    for cid in CASES:
        payload = _packet_payload(cid)
        guided = _prediction(V2, cid)
        observed = _prediction(CONTEXT, cid)
        candidates = []
        for rank, value in enumerate((guided, observed)):
            proposal = value.get("proposal", {})
            service, fault = proposal.get("service"), proposal.get("fault", "unknown")
            candidates.append(
                (
                    int(_supported(payload, service)),
                    int(_direct(payload, service, fault)),
                    int(value.get("status") == "supported"),
                    -rank,
                    value,
                )
            )
        selected = max(candidates, key=lambda row: row[:4])[-1]
        proposal = selected.get("proposal", {})
        combined = dict(selected)
        combined.update(
            {
                "source_runs": {
                    "guided_scorefirst": guided.get("case_id"),
                    "observed_context": observed.get("case_id"),
                },
                "fusion_policy": "supported_then_direct_match_then_supported_status_then_guided",
                "fusion_candidates": [
                    {
                        "service": row[4].get("proposal", {}).get("service"),
                        "fault": row[4].get("proposal", {}).get("fault"),
                        "status": row[4].get("status"),
                    }
                    for row in candidates
                ],
                "proposal": proposal,
            }
        )
        write(RUN / f"after-{cid}.json", combined)
        results[cid] = file_sha(RUN / f"after-{cid}.json")
    write(RUN / "complete.json", {"run_sha256": meta["run_sha256"], "results": results})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("prepare", "fuse"))
    args = parser.parse_args()
    if args.command == "prepare":
        prepare()
    else:
        fuse()


if __name__ == "__main__":
    main()
