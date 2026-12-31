"""Score-first blind run with an explicit service-level candidate table."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
from pathlib import Path

from app.evaluation.blind_scorefirst import CASES, RUN as SOURCE_RUN, TASKS, packet, write
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.heldout_protocol import source_identity

ROOT = Path(__file__).resolve().parents[2]
RUN = ROOT / ".runtime/diagnosis-blind-service-table-20261230"
PROMPT = (
    "Diagnose once from the supplied telemetry. First compare services using the explicit service "
    "table and the packet's localization evidence. Independently supported services are preferred, "
    "but a strong listed service can be selected when no service is independently supported. Do not "
    "let a mechanism score from another service override service localization. After selecting one "
    "service, compare only its hypotheses. Direct changed cpu, mem, disk, socket, loss or "
    "retransmission evidence outranks latency, timeout, request errors, RPC wait and P90/P50 "
    "widening. Loss requires direct loss or retransmission. Use candidate with an exact listed id, "
    "service_only when service is localized but mechanism is unclear, and unknown with null id only "
    "when no service is localizable. Return SinglePassChoice."
)
BUDGET_PROMPT = """Diagnose once. Use the service table to select a listed root-cause service, then choose a mechanism only within that service. Direct resource or packet-loss evidence outranks latency and errors. Return SinglePassChoice with an exact listed hypothesis_id."""


def _table(p):
    payload = p.payload
    by = {}
    for h in payload.get("hypotheses", []):
        service = payload.get("services", {}).get(h.get("service"), {})
        name = service.get("name")
        by.setdefault(name, []).append(h)
    rows = []
    for name, hs in by.items():
        rows.append(
            {
                "service": name,
                "independently_supported": any(
                    payload["services"][h["service"]].get("independently_supported") for h in hs
                ),
                "max_retrieval_score": max(float(h.get("retrieval_score") or 0) for h in hs),
                "hypotheses": [
                    {"id": h.get("id"), "fault": h.get("fault"), "score": h.get("retrieval_score")}
                    for h in hs
                ],
            }
        )
    return sorted(rows, key=lambda row: (-row["max_retrieval_score"], row["service"] or ""))


def prepare():
    if RUN.exists():
        raise ValueError("service_table_exists")
    source = read_json(SOURCE_RUN / "run.json")
    RUN.mkdir(parents=True)
    for cid in CASES:
        write(RUN / f"{cid}-packet.json", read_json(SOURCE_RUN / f"{cid}-packet.json"))
    manifest = read_json(TASKS / "manifest.json")
    run = {
        "schema_version": 1,
        "mode": "registered_holdout_service_table",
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
            "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(),
            "table": True,
            "temperature": 0,
            "max_tokens": 384,
        },
    }
    run["run_sha256"] = digest(run)
    write(RUN / "run.json", run)


async def run():
    import app.evaluation.blind_followup as followup
    from app.core.llm_factory import llm_factory
    from app.evaluation.rcaeval import Pilot
    from app.evaluation.single_pass_journal import AttemptJournal

    followup.RUN = RUN
    followup.PROFILE = "service-table"
    followup.USE_GUIDANCE = True
    followup.FOLLOWUP_PROMPT = PROMPT
    followup.BUDGET_PROMPT = BUDGET_PROMPT
    followup.packet = packet
    model = llm_factory.create_chat_model(model="qwen-max", temperature=0, streaming=False)
    journal = AttemptJournal(
        Path.home() / ".oncall-evaluation/grouped-holdout/service-table.sqlite"
    )
    pilot = Pilot(TASKS)
    meta = read_json(RUN / "run.json")
    results = {}
    for cid in CASES:
        p = packet(cid)
        raw = followup._top_context(pilot.open(cid), p) or {}
        raw["service_table"] = _table(p)
        result = await followup.call(p, model, journal, f"{meta['dataset_id']}:service-table", raw)
        write(RUN / f"after-{cid}.json", result)
        results[cid] = file_sha(RUN / f"after-{cid}.json")
        print(cid, result.get("status"), flush=True)
    write(RUN / "complete.json", {"run_sha256": meta["run_sha256"], "results": results})


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("prepare", "full"))
    args = parser.parse_args()
    if args.command == "prepare":
        prepare()
    else:
        asyncio.run(run())
