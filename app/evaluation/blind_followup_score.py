"""Post-freeze aggregate scorer for the blind follow-up.

The sealed labels are read only here, after all model predictions are complete.
The generated public summary contains no case-level labels or predictions.
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from pathlib import Path

from app.evaluation.blind_successor_score import match, rate
from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.observed_truth import audit_frames
from app.evaluation.single_pass_storage import atomic_json_write

ROOT = Path(__file__).resolve().parents[2]
OLD_RUN = ROOT / ".runtime/diagnosis-blind-successor-20261230"
RUN = Path(
    os.environ.get(
        "BLIND_FOLLOWUP_RUN",
        str(ROOT / ".runtime/diagnosis-blind-followup-20261230"),
    )
)
TASKS = ROOT / ".runtime/rcaeval/grouped-heldout-20261112/tasks"
SEALED = ROOT / ".runtime/rcaeval/grouped-heldout-20261112/sealed/answers.parquet"
DEV = ROOT / ".runtime/rcaeval/heldout-54-v1-sealed/answers.parquet"
MANIFEST_SHA = "119652c3417876a073b58efa1ceb9e26e3d7e6f40a0e1ab20c45bacd9a8ac623"
ANSWERS_SHA = "8405e2040882a1986b3b61e8ce6f3a6336fbaaa353c8dc22317c2fa1f1f252f8"
CASES = tuple(f"case-{i:03}" for i in range(1, 37))


def _read(path):
    return read_json(path)


def _aggregate(predictions, truths):
    counts = Counter()
    states = Counter()
    tokens = 0
    confirmed = 0
    wrong = 0
    failures = Counter()
    cases = {}
    for cid, truth in truths.items():
        p = predictions[cid]
        states[p.get("status", "error")] += 1
        failures[p.get("failure_detail_code", "none")] += int(p.get("status") == "error")
        tokens += p.get("usage", {}).get("total_tokens") or 0
        proposal = match(p, truth)
        counts.update({key: int(value) for key, value in proposal.items()})
        is_confirmed = bool(p.get("confirmed"))
        confirmed += is_confirmed
        wrong += int(is_confirmed and not proposal["joint"])
        cases[cid] = {
            "status": p.get("status", "error"),
            "proposal": proposal,
            "confirmed": is_confirmed,
            "context_source": p.get("context_source"),
        }
    n = len(truths)
    return {
        "states": dict(states),
        "failure_detail_codes": {k: v for k, v in failures.items() if k != "none"},
        "tokens": tokens,
        "proposal": {key: rate(counts[key], n) for key in ("service", "mechanism", "joint")},
        "confirmed": rate(confirmed, n),
        "wrong_confirmed": rate(wrong, confirmed),
        "cases": cases,
    }


def verify(summary_path=None):
    run = _read(RUN / "run.json")
    if file_sha(TASKS / "manifest.json") != MANIFEST_SHA or file_sha(SEALED) != ANSWERS_SHA:
        raise ValueError("holdout_commitment_changed")
    if digest({k: v for k, v in run.items() if k != "run_sha256"}) != run.get("run_sha256"):
        raise ValueError("run_binding_changed")
    complete = _read(RUN / "complete.json")
    if complete.get("run_sha256") != run.get("run_sha256"):
        raise ValueError("predictions_not_complete")
    for cid in CASES:
        path = RUN / f"after-{cid}.json"
        if complete["results"].get(cid) != file_sha(path):
            raise ValueError("prediction_hash_changed")

    import pandas as pd

    manifest = _read(TASKS / "manifest.json")
    dev = pd.read_parquet(DEV)
    test = pd.read_parquet(SEALED)
    isolation = audit_frames(manifest, dev, test)
    truths = {
        row.case_id: {
            "service": row.root_cause_service,
            "fault": row.fault,
            "system": row.system,
        }
        for row in test.itertuples()
    }
    baseline = {cid: _read(OLD_RUN / f"before-{cid}.json") for cid in CASES}
    followup = {cid: _read(RUN / f"after-{cid}.json") for cid in CASES}
    before = _aggregate(baseline, truths)
    after = _aggregate(followup, truths)
    paired = {}
    for key in ("service", "mechanism", "joint"):
        changes = [
            int(after["cases"][cid]["proposal"][key]) - int(before["cases"][cid]["proposal"][key])
            for cid in CASES
        ]
        paired[key] = {
            "gained": changes.count(1),
            "lost": changes.count(-1),
            "delta_pp": 100 * sum(changes) / len(changes),
        }
    context_sources = Counter(p.get("context_source", "none") for p in followup.values())
    report = {
        "schema": "oncall.blind.followup.v1",
        "dataset_id": run["dataset_id"],
        "run_sha256": run["run_sha256"],
        "previous_run_sha256": run["previous_run_sha256"],
        "final_prediction_digest": digest(complete),
        "isolation": isolation,
        "n": len(truths),
        "model": "qwen-max",
        "production_eligible": False,
        "before": {k: v for k, v in before.items() if k != "cases"},
        "after": {k: v for k, v in after.items() if k != "cases"},
        "paired": paired,
        "context_sources": dict(context_sources),
        "execution": {
            "before": rate(
                sum(v.get("status") != "error" for v in baseline.values()), len(baseline)
            ),
            "after": rate(
                sum(v.get("status") != "error" for v in followup.values()), len(followup)
            ),
        },
        "strategy": {
            "name": "service-first localization with bounded anonymous context",
            "context_policy": "top_changed_family_per_service_bounded_or_none",
            "label_access": "post_freeze_scorer_only",
        },
        "cases": {
            cid: {"before": before["cases"][cid], "after": after["cases"][cid]} for cid in CASES
        },
    }
    atomic_json_write(RUN / "score.json", report)
    public = {k: v for k, v in report.items() if k != "cases"}
    if summary_path:
        atomic_json_write(summary_path, public)
        print("SHA256", file_sha(summary_path))
    print(
        json.dumps(
            {k: report[k] for k in ("before", "after", "paired", "execution", "isolation")},
            ensure_ascii=False,
        )
    )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args()
    verify(args.summary)
