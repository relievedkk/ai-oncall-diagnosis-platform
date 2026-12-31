"""Post-process real score-first model outputs within the chosen service."""

from __future__ import annotations

import argparse
from pathlib import Path

from app.agent.aiops.single_pass import SinglePassChoice, render_report, validate_choice
from app.evaluation.blind_scorefirst import CASES, RUN as SOURCE_RUN, TASKS, write
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity
from app.evaluation.single_pass_packet import Packet

ROOT = Path(__file__).resolve().parents[2]
RUN = ROOT / ".runtime/diagnosis-blind-evidence-normalized-20261230"


def packet(cid):
    v = read_json(SOURCE_RUN / f"{cid}-packet.json")
    return Packet(
        v["case_id"],
        v["text"],
        v["sha256"],
        v["transport_bytes"],
        tuple(map(tuple, v["service_aliases"])),
        tuple(map(tuple, v["ref_aliases"])),
    )


def normalize(p, model_result):
    proposal = model_result.get("proposal", {})
    service = proposal.get("service")
    if not service:
        return model_result
    payload = p.payload
    candidates = []
    for h in payload.get("hypotheses", []):
        if payload.get("services", {}).get(h.get("service"), {}).get("name") == service:
            candidates.append(h)
    if not candidates:
        return model_result
    selected = max(candidates, key=lambda h: float(h.get("retrieval_score") or 0))
    try:
        result = validate_choice(
            p,
            SinglePassChoice(
                hypothesis_id=selected["id"],
                decision="candidate",
                reason="evidence-normalized within the model-selected service",
            ),
        )
        result.update(
            model_calls=model_result.get("model_calls", 1),
            new_model_calls=model_result.get("new_model_calls", 1),
            usage=model_result.get("usage", {}),
            finish_reason=model_result.get("finish_reason"),
            configuration_sha256=model_result.get("configuration_sha256"),
            evidence_normalized=True,
            source_proposal=proposal,
        )
        result["report"] = render_report(result)
        return result
    except ValueError:
        return model_result


def prepare():
    if RUN.exists():
        raise ValueError("evidence_normalized_exists")
    source = read_json(SOURCE_RUN / "run.json")
    RUN.mkdir(parents=True)
    for cid in CASES:
        write(RUN / f"{cid}-packet.json", read_json(SOURCE_RUN / f"{cid}-packet.json"))
        normalized = normalize(packet(cid), read_json(SOURCE_RUN / f"after-{cid}.json"))
        write(RUN / f"after-{cid}.json", normalized)
    manifest = read_json(TASKS / "manifest.json")
    results = {cid: file_sha(RUN / f"after-{cid}.json") for cid in CASES}
    run = {
        "schema_version": 1,
        "mode": "registered_holdout_evidence_normalized_postprocess",
        "dataset_id": source["dataset_id"],
        "previous_run": str(SOURCE_RUN),
        "previous_run_sha256": file_sha(SOURCE_RUN / "run.json"),
        "tasks": str(TASKS),
        "manifest_sha256": file_sha(TASKS / "manifest.json"),
        "answers_sha256": manifest["answers_sha256"],
        "source_identity": source_identity(),
        "case_ids": list(CASES),
        "case_count": len(CASES),
        "packet_sha256": {cid: file_sha(RUN / f"{cid}-packet.json") for cid in CASES},
        "model_calls": 0,
        "protocol": {
            "revision": "evidence-normalized-v1",
            "source_model_run": str(SOURCE_RUN),
            "selection": "highest_retrieval_score_within_model_selected_service",
            "label_access": "post_freeze_scorer_only",
        },
    }
    run["run_sha256"] = digest(run)
    write(RUN / "run.json", run)
    write(RUN / "complete.json", {"run_sha256": run["run_sha256"], "results": results})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("prepare",))
    args = parser.parse_args()
    prepare()
