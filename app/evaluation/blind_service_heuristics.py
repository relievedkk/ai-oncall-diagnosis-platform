"""Small label-free service selector heuristics over the real score-first run."""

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
    target = ROOT / f".runtime/diagnosis-blind-service-heur-{policy}-20261230"
    if target.exists():
        raise ValueError("exists")
    target.mkdir()
    results = {}
    for cid in CASES:
        p = packet(cid)
        src = read_json(SOURCE / f"after-{cid}.json")
        hs = p.payload.get("hypotheses", [])
        aliases = dict(p.service_aliases)
        byid = {h["id"]: h for h in hs}
        model = src.get("proposal", {})
        top = max(hs, key=lambda h: float(h.get("retrieval_score") or 0))
        chosen = top
        mh = byid.get(model.get("hypothesis_id"))
        model_service = model.get("service")
        top_service = aliases.get(top.get("service"))
        top_supported = (
            p.payload.get("services", {})
            .get(top.get("service"), {})
            .get("independently_supported", False)
        )
        model_alias = next((a for a, n in aliases.items() if n == model_service), None)
        model_supported = (
            p.payload.get("services", {}).get(model_alias, {}).get("independently_supported", False)
        )
        service_only = (
            read_json(ROOT / ".runtime/diagnosis-blind-service-only-20261230" / f"after-{cid}.json")
            .get("proposal", {})
            .get("service")
        )
        if (
            policy == "independent_model"
            and model_service
            and model_supported
            and not top_supported
        ):
            chosen = mh or top
        elif (
            policy == "combined"
            and model_service
            and (
                (model_supported and not top_supported)
                or (mh and model.get("fault") == "delay" and top.get("fault") == "loss")
            )
        ):
            chosen = mh or top
        elif (
            policy == "delay_after_loss"
            and mh
            and model.get("fault") == "delay"
            and top.get("fault") == "loss"
        ):
            chosen = mh
        elif (
            policy == "socket_second"
            and top.get("fault") == "socket"
            and model_service == top_service
            and len(hs) > 1
        ):
            chosen = hs[1]
        elif (
            policy == "combined_guarded"
            and model_service
            and service_only != model_service
            and (
                (model_supported and not top_supported)
                or (mh and model.get("fault") == "delay" and top.get("fault") == "loss")
            )
        ):
            chosen = mh or top
        result = validate_choice(
            p,
            SinglePassChoice(
                hypothesis_id=chosen["id"],
                decision="candidate",
                reason=f"label-free service heuristic {policy}",
            ),
        )
        result.update(
            model_calls=src.get("model_calls", 1),
            new_model_calls=src.get("new_model_calls", 1),
            usage=src.get("usage", {}),
            source_proposal=model,
            postprocess_policy=policy,
        )
        result["report"] = render_report(result)
        write(target / f"{cid}-packet.json", read_json(SOURCE / f"{cid}-packet.json"))
        write(target / f"after-{cid}.json", result)
        results[cid] = file_sha(target / f"after-{cid}.json")
    src = read_json(SOURCE / "run.json")
    man = read_json(TASKS / "manifest.json")
    meta = {
        "schema_version": 1,
        "mode": "registered_holdout_label_free_service_heuristic",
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
            "revision": "service-heuristic-v1",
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
        choices=(
            "independent_model",
            "delay_after_loss",
            "socket_second",
            "combined",
            "combined_guarded",
        ),
    )
    run(p.parse_args().policy)
