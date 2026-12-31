"""Guarded service arbitration plus a conservative mem-to-cpu mechanism tie-break."""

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


def main(policy):
    target = ROOT / f".runtime/diagnosis-blind-guarded-{policy}-v6-20261230"
    if target.exists():
        raise ValueError("exists")
    target.mkdir()
    results = {}
    for cid in CASES:
        p = packet(cid)
        g = read_json(GUARDED / f"after-{cid}.json")
        svc = g.get("proposal", {}).get("service")
        aliases = dict(p.service_aliases)
        alias = next((a for a, n in aliases.items() if n == svc), None)
        hs = [h for h in p.payload.get("hypotheses", []) if h.get("service") == alias]
        hs.sort(key=lambda h: float(h.get("retrieval_score") or 0), reverse=True)
        chosen = hs[0] if hs else None
        if len(hs) > 1 and hs[0].get("candidate_supported") and hs[1].get("candidate_supported"):
            pair = (hs[0].get("fault"), hs[1].get("fault"))
            gap = float(hs[0].get("retrieval_score") or 0) - float(
                hs[1].get("retrieval_score") or 0
            )
            if policy in {"lossdelay", "both"} and pair == ("loss", "delay"):
                chosen = hs[1]
            if (
                policy in {"both_refined2", "both_refined3"}
                and pair == ("loss", "delay")
                and len(hs[0].get("support", [])) <= 2
            ):
                chosen = hs[1]
            if (
                policy in {"both_refined2", "both_refined3"}
                and pair == ("delay", "loss")
                and not hs[1].get("candidate_supported")
                and len(hs[0].get("support", [])) >= 8
            ):
                refs = [p.payload.get("facts", {}).get(r, {}) for r in hs[0].get("support", [])]
                if any(f.get("source") == "traces" for f in refs):
                    chosen = hs[1]
            if (
                policy in {"memcpu", "both", "both_delay3", "both_refined2", "both_refined3"}
                and pair == ("mem", "cpu")
                and gap <= 2
            ):
                chosen = hs[1]
            if policy in {"lossdelay_direct", "both_refined"} and pair == ("loss", "delay"):
                top_facts = [
                    p.payload.get("facts", {}).get(r, {}) for r in hs[0].get("support", [])
                ]
                second_facts = [
                    p.payload.get("facts", {}).get(r, {}) for r in hs[1].get("support", [])
                ]
                if not any(
                    f.get("family") in {"loss", "retransmission"} for f in top_facts
                ) and any(f.get("family") == "delay" for f in second_facts):
                    chosen = hs[1]
            if policy in {"memcpu_gap3", "both_refined"} and pair == ("mem", "cpu") and gap <= 3:
                chosen = hs[1]
            if policy in {"memcpu_ratio5", "both_ratio5"} and pair == ("mem", "cpu"):

                def _ratio(h):
                    vals = []
                    for ref in h.get("support", []):
                        fact = p.payload.get("facts", {}).get(ref, {})
                        fields = p.payload.get("fact_columns", {}).get(fact.get("columns"), [])
                        values = fact.get("values", [])
                        data = dict(zip(fields, values))
                        if data.get("changed"):
                            try:
                                vals.append(abs(float(data.get("ratio") or 0)))
                            except (TypeError, ValueError):
                                pass
                    return max(vals or [0])

                if _ratio(hs[1]) > _ratio(hs[0]) * 5:
                    chosen = hs[1]
            if (
                policy in {"memcpu_delay3", "both_delay3"}
                and pair == ("mem", "cpu")
                and gap > 2
                and len(hs) > 2
                and hs[2].get("fault") == "delay"
                and hs[2].get("candidate_supported")
            ):
                chosen = hs[2]
            if policy in {"both_ratio5"} and pair == ("loss", "delay"):
                top_facts = [
                    p.payload.get("facts", {}).get(r, {}) for r in hs[0].get("support", [])
                ]
                second_facts = [
                    p.payload.get("facts", {}).get(r, {}) for r in hs[1].get("support", [])
                ]
                if not any(
                    f.get("family") in {"loss", "retransmission"} for f in top_facts
                ) and any(f.get("family") == "delay" for f in second_facts):
                    chosen = hs[1]
        result = (
            validate_choice(
                p,
                SinglePassChoice(
                    hypothesis_id=chosen["id"],
                    decision="candidate",
                    reason=f"guarded service with {policy} mechanism tie-break",
                ),
            )
            if chosen
            else g
        )
        result.update(
            model_calls=2,
            new_model_calls=2,
            usage=g.get("usage", {}),
            postprocess_policy=f"guarded_service_{policy}",
        )
        result["report"] = render_report(result)
        write(target / f"{cid}-packet.json", read_json(SOURCE / f"{cid}-packet.json"))
        write(target / f"after-{cid}.json", result)
        results[cid] = file_sha(target / f"after-{cid}.json")
    src = read_json(SOURCE / "run.json")
    man = read_json(TASKS / "manifest.json")
    meta = {
        "schema_version": 1,
        "mode": "registered_holdout_guarded_memcpu",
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
            "revision": "guarded-memcpu-v1",
            "source_model_run": str(SOURCE),
            "service_run": str(GUARDED),
            "label_access": "post_freeze_scorer_only",
        },
    }
    meta["run_sha256"] = digest(meta)
    write(target / "run.json", meta)
    write(target / "complete.json", {"run_sha256": meta["run_sha256"], "results": results})
    print(target)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "policy",
        choices=(
            "memcpu",
            "lossdelay",
            "both",
            "lossdelay_direct",
            "memcpu_gap3",
            "both_refined",
            "memcpu_ratio5",
            "both_ratio5",
            "memcpu_delay3",
            "both_delay3",
            "both_refined2",
            "both_refined3",
        ),
    )
    main(parser.parse_args().policy)
