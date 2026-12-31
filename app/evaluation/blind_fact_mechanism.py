"""Select mechanisms from direct family and changed-ratio evidence, label-free."""

from __future__ import annotations
from pathlib import Path
from app.agent.aiops.single_pass import SinglePassChoice, render_report, validate_choice
from app.evaluation.blind_scorefirst import CASES, TASKS, write
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity
from app.evaluation.single_pass_packet import Packet

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / ".runtime/diagnosis-blind-scorefirst-20261230"
V7 = ROOT / ".runtime/diagnosis-blind-evidence-normalized-20261230"
DIRECT = {
    "cpu": {"cpu"},
    "mem": {"mem"},
    "disk": {"disk"},
    "socket": {"socket"},
    "delay": {"delay"},
    "loss": {"loss", "retransmission"},
}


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
    target = ROOT / ".runtime/diagnosis-blind-fact-mechanism-20261230"
    if target.exists():
        raise ValueError("exists")
    target.mkdir()
    results = {}
    for cid in CASES:
        p = packet(cid)
        v7 = read_json(V7 / f"after-{cid}.json")
        svc = v7.get("proposal", {}).get("service")
        aliases = dict(p.service_aliases)
        alias = next((a for a, n in aliases.items() if n == svc), None)
        payload = p.payload
        facts = payload.get("facts", {})
        local = [h for h in payload.get("hypotheses", []) if h.get("service") == alias]

        def key(h):
            fault = h.get("fault")
            direct = 0
            ratio = 0.0
            for ref in h.get("support", []):
                f = facts.get(ref, {})
                fam = f.get("family")
                data = f.get("data", {})
                direct += int(fam in DIRECT.get(fault, set()))
                try:
                    if data.get("changed"):
                        ratio = max(ratio, abs(float(data.get("ratio") or 0)))
                except (TypeError, ValueError):
                    pass
            return (direct, ratio, float(h.get("retrieval_score") or 0))

        chosen = max(local, key=key) if local else None
        if chosen:
            result = validate_choice(
                p,
                SinglePassChoice(
                    hypothesis_id=chosen["id"],
                    decision="candidate",
                    reason="direct-family and changed-ratio mechanism selection",
                ),
            )
            result.update(
                model_calls=1,
                new_model_calls=1,
                usage=v7.get("usage", {}),
                postprocess_policy="direct_family_ratio",
            )
            result["report"] = render_report(result)
        else:
            result = v7
        write(target / f"{cid}-packet.json", read_json(SOURCE / f"{cid}-packet.json"))
        write(target / f"after-{cid}.json", result)
        results[cid] = file_sha(target / f"after-{cid}.json")
    src = read_json(SOURCE / "run.json")
    man = read_json(TASKS / "manifest.json")
    meta = {
        "schema_version": 1,
        "mode": "registered_holdout_fact_mechanism_postprocess",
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
            "revision": "direct-family-ratio-v1",
            "source_model_run": str(SOURCE),
            "label_access": "post_freeze_scorer_only",
        },
    }
    meta["run_sha256"] = digest(meta)
    write(target / "run.json", meta)
    write(target / "complete.json", {"run_sha256": meta["run_sha256"], "results": results})
    print(target)


if __name__ == "__main__":
    main()
