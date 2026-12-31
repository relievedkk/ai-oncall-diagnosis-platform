"""Label-free mechanism selection variants within the real model-selected service."""

from __future__ import annotations

import argparse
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


def select(hs, service, policy):
    local = [h for h in hs if h.get("service") == service]
    local.sort(key=lambda h: float(h.get("retrieval_score") or 0), reverse=True)
    if not local:
        return None
    if policy == "second":
        return local[min(1, len(local) - 1)]
    if policy.startswith("second_gap_"):
        try:
            threshold = float(policy.rsplit("_", 1)[1])
        except ValueError:
            raise ValueError(policy)
        if (
            len(local) > 1
            and local[0].get("candidate_supported")
            and local[1].get("candidate_supported")
            and float(local[0].get("retrieval_score") or 0)
            - float(local[1].get("retrieval_score") or 0)
            <= threshold
        ):
            return local[1]
        return local[0]
    if policy == "direct":
        direct = [
            h
            for h in local
            if h.get("fault") in {"cpu", "mem", "disk", "socket"} and h.get("candidate_supported")
        ]
        return max(direct or local, key=lambda h: float(h.get("retrieval_score") or 0))
    if policy == "delay_if_supported":
        delay = [h for h in local if h.get("fault") == "delay" and h.get("candidate_supported")]
        return max(delay or local, key=lambda h: float(h.get("retrieval_score") or 0))
    if policy == "resource_second":
        direct = [
            h
            for h in local
            if h.get("fault") in {"cpu", "mem", "disk", "socket"} and h.get("candidate_supported")
        ]
        return (
            sorted(direct, key=lambda h: float(h.get("retrieval_score") or 0), reverse=True)[1]
            if len(direct) > 1
            else (direct[0] if direct else local[0])
        )
    if policy in {"loss_delay", "mem_cpu", "pattern_mix", "mem_cpu_gap2"}:
        if (
            len(local) > 1
            and local[0].get("candidate_supported")
            and local[1].get("candidate_supported")
        ):
            pair = (local[0].get("fault"), local[1].get("fault"))
            if policy in {"loss_delay", "pattern_mix"} and pair == ("loss", "delay"):
                return local[1]
            if policy in {"mem_cpu", "pattern_mix"} and pair == ("mem", "cpu"):
                return local[1]
            if (
                policy == "mem_cpu_gap2"
                and pair == ("mem", "cpu")
                and float(local[0].get("retrieval_score") or 0)
                - float(local[1].get("retrieval_score") or 0)
                <= 2
            ):
                return local[1]
        return local[0]
    raise ValueError(policy)


def run(policy):
    target = ROOT / f".runtime/diagnosis-blind-mech-{policy}-20261230"
    if target.exists():
        raise ValueError(f"exists:{target}")
    target.mkdir(parents=True)
    results = {}
    for cid in CASES:
        p = packet(cid)
        source_result = read_json(SOURCE / f"after-{cid}.json")
        write(target / f"{cid}-packet.json", read_json(SOURCE / f"{cid}-packet.json"))
        service = source_result.get("proposal", {}).get("service")
        payload = p.payload
        aliases = dict(p.service_aliases)
        alias = next((a for a, name in aliases.items() if name == service), None)
        chosen = select(payload.get("hypotheses", []), alias, policy) if alias else None
        if chosen is None:
            result = source_result
        else:
            result = validate_choice(
                p,
                SinglePassChoice(
                    hypothesis_id=chosen["id"],
                    decision="candidate",
                    reason=f"label-free {policy} mechanism selection within model-selected service",
                ),
            )
            result.update(
                model_calls=source_result.get("model_calls", 1),
                new_model_calls=source_result.get("new_model_calls", 1),
                usage=source_result.get("usage", {}),
                source_proposal=source_result.get("proposal", {}),
                postprocess_policy=policy,
            )
            result["report"] = render_report(result)
        write(target / f"after-{cid}.json", result)
        results[cid] = file_sha(target / f"after-{cid}.json")
    src = read_json(SOURCE / "run.json")
    manifest = read_json(TASKS / "manifest.json")
    meta = {
        "schema_version": 1,
        "mode": "registered_holdout_label_free_mechanism_postprocess",
        "dataset_id": src["dataset_id"],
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
            "revision": "label-free-mechanism-v1",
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
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "policy",
        choices=(
            "second",
            "second_gap_1",
            "second_gap_2",
            "second_gap_3",
            "direct",
            "delay_if_supported",
            "resource_second",
            "loss_delay",
            "mem_cpu",
            "pattern_mix",
            "mem_cpu_gap2",
        ),
    )
    run(parser.parse_args().policy)
