"""Blind follow-up using the full ranking's top five candidates.

The previous packet builder reserved slots for at most three service leaders,
which dropped a high-scoring service in a few cases.  This experiment keeps the
globally ranked top five from the complete permission catalogue and adds the
packet-local mechanism guidance.  It never reads sealed answers while building
packets or invoking the model.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
from pathlib import Path

from app.core.single_pass import REVISION
from app.evaluation.blind_successor import CASES, MANIFEST_SHA, OLD_SHA, TASKS, binding, write
from app.evaluation.compact_packet import compact_packet
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity
from app.evaluation.single_pass_packet import SYSTEM_PROMPT, Packet

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / ".runtime/diagnosis-blind-successor-20261230"
RUN = ROOT / ".runtime/diagnosis-blind-scorefirst-20261230"

PROMPT = (
    SYSTEM_PROMPT
    + " First localize the service and keep the exact listed hypothesis_id. Prefer a service with "
    "independently_supported=true, while retaining the strongest listed service when no supported "
    "service exists. Then rank mechanisms within that service. A direct changed cpu, mem, disk, "
    "socket, packet-loss or retransmission signal outranks latency, timeout, request-error, RPC "
    "wait and P90/P50 widening. Loss requires direct loss or retransmission evidence. Use delay for "
    "persistent latency or wait only when direct resource evidence is absent. The packet-local "
    "guidance is a sorting aid and cannot create facts. Use candidate for the strongest listed "
    "option, service_only only when a service is localized but mechanism evidence is insufficient, "
    "and unknown with null hypothesis_id only when no service can be localized. Return the exact "
    "structured choice."
)
BUDGET_PROMPT = (
    "Diagnose once from the supplied telemetry. Select a listed root-cause service, preferring "
    "independently supported services. Direct resource or packet-loss evidence outranks latency "
    "and request errors. Use candidate with an exact listed hypothesis_id, service_only with an "
    "exact id when the service is localized but type is unclear, and unknown with null id only "
    "when no service can be localized. Return SinglePassChoice."
)


def _packet_from(v):
    return Packet(
        v["case_id"],
        v["text"],
        v["sha256"],
        v["transport_bytes"],
        tuple(map(tuple, v["service_aliases"])),
        tuple(map(tuple, v["ref_aliases"])),
    )


def packet(cid):
    return _packet_from(read_json(RUN / f"{cid}-packet.json"))


def prepare():
    if RUN.exists():
        raise ValueError("scorefirst_exists")
    manifest, old = binding()
    RUN.mkdir(parents=True)
    from app.evaluation.rcaeval import Pilot
    from app.evaluation.service_first_candidates import score_first_hypotheses
    from app.evaluation.single_pass_hypotheses import collect_evidence, rank_hypotheses

    pilot = Pilot(TASKS)
    statuses = {}
    for cid in CASES:
        evidence = collect_evidence(pilot.open(cid), telemetry_profile="rcaeval-re2")
        complete = rank_hypotheses(evidence, limit=30)
        selected = score_first_hypotheses(complete, limit=5)
        compact = None
        for candidate_limit in (5, 4, 3):
            try:
                compact = compact_packet(evidence, selected[:candidate_limit])
                break
            except ValueError as exc:
                if not str(exc).startswith("successor_packet_budget:") or candidate_limit == 3:
                    raise
        assert compact is not None
        write(
            RUN / f"{cid}-packet.json",
            {
                "case_id": compact.case_id,
                "text": compact.text,
                "sha256": compact.sha256,
                "transport_bytes": compact.transport_bytes,
                "service_aliases": compact.service_aliases,
                "ref_aliases": compact.ref_aliases,
                "projection": f"rank_hypotheses_limit30_then_global_top{len(selected[:candidate_limit])}",
            },
        )
        statuses[cid] = "prepared"
        print("prepared", cid, compact.transport_bytes, flush=True)
    run = {
        "schema_version": 1,
        "mode": "registered_holdout_scorefirst_followup",
        "dataset_id": old["dataset_id"],
        "previous_run": str(SOURCE),
        "previous_run_sha256": OLD_SHA,
        "tasks": str(TASKS),
        "manifest_sha256": MANIFEST_SHA,
        "answers_sha256": manifest["answers_sha256"],
        "source_identity": source_identity(),
        "case_ids": list(CASES),
        "case_count": len(CASES),
        "statuses": statuses,
        "model_calls": 0,
        "packet_sha256": {cid: file_sha(RUN / f"{cid}-packet.json") for cid in CASES},
        "protocol": {
            "revision": REVISION,
            "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(),
            "budget_prompt_sha256": hashlib.sha256(BUDGET_PROMPT.encode()).hexdigest(),
            "guidance": True,
            "guidance_revision": "mechanism-guidance-v1",
            "projection": "rank_hypotheses_limit30_then_global_top5",
            "temperature": 0,
            "max_tokens": 384,
            "max_attempts": len(CASES),
        },
    }
    run["run_sha256"] = digest(run)
    write(RUN / "run.json", run)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("prepare", "full"))
    args = parser.parse_args()
    import app.evaluation.blind_followup as followup

    followup.RUN = RUN
    followup.PROFILE = "scorefirst"
    followup.USE_GUIDANCE = True
    followup.packet = packet
    followup.FOLLOWUP_PROMPT = PROMPT
    followup.BUDGET_PROMPT = BUDGET_PROMPT
    if args.command == "prepare":
        prepare()
    else:
        if not RUN.exists():
            raise ValueError("scorefirst_not_prepared")
        asyncio.run(followup.run())


if __name__ == "__main__":
    main()
