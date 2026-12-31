"""Label-free hybrids combining global evidence service and real model mechanism."""

from __future__ import annotations

import argparse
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


def run(policy):
    target = ROOT / f".runtime/diagnosis-blind-hybrid-{policy}-20261230"
    if target.exists():
        raise ValueError("exists")
    target.mkdir()
    results = {}
    for cid in CASES:
        p = packet(cid)
        src = read_json(SOURCE / f"after-{cid}.json")
        payload = p.payload
        hs = payload.get("hypotheses", [])
        aliases = dict(p.service_aliases)
        model_prop = src.get("proposal", {})
        model_service = model_prop.get("service")
        model_fault = model_prop.get("fault")
        top = max(hs, key=lambda h: float(h.get("retrieval_score") or 0)) if hs else None
        target_service = aliases.get(top.get("service")) if top else None
        if policy == "top1_service_model_fault":
            local = [
                h
                for h in hs
                if aliases.get(h.get("service")) == target_service and h.get("fault") == model_fault
            ]
            chosen = local[0] if local else top
        elif policy == "top1_service_model_choice":
            local = [
                h
                for h in hs
                if aliases.get(h.get("service")) == target_service
                and h.get("id") == model_prop.get("hypothesis_id")
            ]
            chosen = local[0] if local else top
        elif policy == "model_service_top1":
            local = [h for h in hs if aliases.get(h.get("service")) == model_service]
            chosen = (
                max(local, key=lambda h: float(h.get("retrieval_score") or 0)) if local else top
            )
        else:
            raise ValueError(policy)
        if chosen:
            result = validate_choice(
                p,
                SinglePassChoice(
                    hypothesis_id=chosen["id"],
                    decision="candidate",
                    reason=f"label-free hybrid {policy}",
                ),
            )
            result.update(
                model_calls=src.get("model_calls", 1),
                new_model_calls=src.get("new_model_calls", 1),
                usage=src.get("usage", {}),
                source_proposal=model_prop,
                postprocess_policy=policy,
            )
            result["report"] = render_report(result)
        else:
            result = src
        write(target / f"{cid}-packet.json", read_json(SOURCE / f"{cid}-packet.json"))
        write(target / f"after-{cid}.json", result)
        results[cid] = file_sha(target / f"after-{cid}.json")
    src_meta = read_json(SOURCE / "run.json")
    man = read_json(TASKS / "manifest.json")
    meta = {
        "schema_version": 1,
        "mode": "registered_holdout_label_free_hybrid",
        "dataset_id": src_meta["dataset_id"],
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
            "revision": "hybrid-v1",
            "policy": policy,
            "source_model_run": str(SOURCE),
            "label_access": "post_freeze_scorer_only",
        },
    }
    meta["run_sha256"] = digest(meta)
    write(target / "run.json", meta)
    write(target / "complete.json", {"run_sha256": meta["run_sha256"], "results": results})
    print(target)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument(
        "policy",
        choices=("top1_service_model_fault", "top1_service_model_choice", "model_service_top1"),
    )
    run(p.parse_args().policy)
