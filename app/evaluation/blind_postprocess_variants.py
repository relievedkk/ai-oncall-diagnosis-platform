"""Evaluate deterministic, label-free post-processing over a real model run."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

from app.agent.aiops.single_pass import SinglePassChoice, render_report, validate_choice
from app.evaluation.blind_scorefirst import CASES, TASKS, write
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity
from app.evaluation.single_pass_packet import Packet

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / ".runtime/diagnosis-blind-scorefirst-20261230"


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


def choose(hypotheses, policy):
    if not hypotheses:
        return None
    if policy == "top1":
        return max(hypotheses, key=lambda h: float(h.get("retrieval_score") or 0))
    by_service = defaultdict(list)
    for h in hypotheses:
        by_service[h.get("service")].append(h)
    if policy == "service_sum":
        service = max(
            by_service,
            key=lambda s: sum(float(h.get("retrieval_score") or 0) for h in by_service[s][:2]),
        )
    elif policy == "service_mean":
        service = max(
            by_service,
            key=lambda s: (
                sum(float(h.get("retrieval_score") or 0) for h in by_service[s])
                / len(by_service[s])
            ),
        )
    elif policy == "supported_service":
        service = max(
            by_service,
            key=lambda s: (
                max(bool(h.get("candidate_supported")) for h in by_service[s]),
                max(float(h.get("retrieval_score") or 0) for h in by_service[s]),
            ),
        )
    else:
        raise ValueError(policy)
    return max(by_service[service], key=lambda h: float(h.get("retrieval_score") or 0))


def run(policy):
    target = ROOT / f".runtime/diagnosis-blind-post-{policy}-20261230"
    if target.exists():
        raise ValueError(f"exists:{target}")
    source = read_json(SOURCE / "run.json")
    target.mkdir(parents=True)
    results = {}
    for cid in CASES:
        p = packet(cid)
        write(target / f"{cid}-packet.json", read_json(SOURCE / f"{cid}-packet.json"))
        model_result = read_json(SOURCE / f"after-{cid}.json")
        hs = p.payload.get("hypotheses", [])
        selected = choose(hs, policy)
        if selected is None:
            result = model_result
        else:
            result = validate_choice(
                p,
                SinglePassChoice(
                    hypothesis_id=selected["id"],
                    decision="candidate",
                    reason=f"label-free {policy} evidence selection",
                ),
            )
            result.update(
                model_calls=model_result.get("model_calls", 1),
                new_model_calls=model_result.get("new_model_calls", 1),
                usage=model_result.get("usage", {}),
                source_proposal=model_result.get("proposal", {}),
                postprocess_policy=policy,
            )
            result["report"] = render_report(result)
        write(target / f"after-{cid}.json", result)
        results[cid] = file_sha(target / f"after-{cid}.json")
    manifest = read_json(TASKS / "manifest.json")
    run_meta = {
        "schema_version": 1,
        "mode": "registered_holdout_label_free_postprocess",
        "dataset_id": source["dataset_id"],
        "previous_run": str(SOURCE),
        "previous_run_sha256": file_sha(SOURCE / "run.json"),
        "tasks": str(TASKS),
        "manifest_sha256": file_sha(TASKS / "manifest.json"),
        "answers_sha256": manifest["answers_sha256"],
        "source_identity": source_identity(),
        "case_ids": list(CASES),
        "case_count": len(CASES),
        "packet_sha256": {cid: file_sha(target / f"{cid}-packet.json") for cid in CASES},
        "model_calls": 0,
        "protocol": {
            "revision": "label-free-postprocess-v1",
            "policy": policy,
            "source_model_run": str(SOURCE),
            "label_access": "post_freeze_scorer_only",
        },
    }
    run_meta["run_sha256"] = digest(run_meta)
    write(target / "run.json", run_meta)
    write(target / "complete.json", {"run_sha256": run_meta["run_sha256"], "results": results})
    print(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "policy", choices=("top1", "service_sum", "service_mean", "supported_service")
    )
    run(parser.parse_args().policy)
