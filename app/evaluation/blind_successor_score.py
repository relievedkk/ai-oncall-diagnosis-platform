"""Post-freeze scorer for the independent registered holdout successor."""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from pathlib import Path

from app.evaluation.heldout_dataset import digest, file_sha, read_json
from app.evaluation.observed_truth import audit_frames
from app.evaluation.single_pass_storage import atomic_json_write

ROOT = Path(__file__).resolve().parents[2]
RUN = Path(os.environ.get("BLIND_SCORE_RUN", ROOT / ".runtime/diagnosis-blind-successor-20261230"))
TASKS = ROOT / ".runtime/rcaeval/grouped-heldout-20261112/tasks"
SEALED = ROOT / ".runtime/rcaeval/grouped-heldout-20261112/sealed/answers.parquet"
DEV = ROOT / ".runtime/rcaeval/heldout-54-v1-sealed/answers.parquet"
MANIFEST_SHA = "119652c3417876a073b58efa1ceb9e26e3d7e6f40a0e1ab20c45bacd9a8ac623"
ANSWERS_SHA = "8405e2040882a1986b3b61e8ce6f3a6336fbaaa353c8dc22317c2fa1f1f252f8"


def rate(n, d):
    return {"n": n, "d": d, "rate": None if not d else n / d}


def read_prediction(v, c):
    return read_json(RUN / f"{v}-{c}.json")


def read_context(c):
    for name in (
        f"context-{c}.json",
        f"context2-{c}.json",
        f"context3-{c}.json",
        f"context4-{c}.json",
    ):
        path = RUN / name
        if path.exists():
            value = read_json(path)
            if value.get("status") != "error":
                return value, name.split("-")[0]
    return None, None


def match(p, truth, prefix=""):
    q = p.get("proposal", {}) if not prefix else p
    service = q.get(prefix + "service") if prefix else q.get("service")
    fault = q.get(prefix + "fault") if prefix else q.get("fault")
    return {
        "service": service == truth["service"],
        "mechanism": fault == truth["fault"],
        "joint": service == truth["service"] and fault == truth["fault"],
    }


def verify():
    run = read_json(RUN / "run.json")
    if file_sha(TASKS / "manifest.json") != MANIFEST_SHA or file_sha(SEALED) != ANSWERS_SHA:
        raise ValueError("holdout_commitment_changed")
    if not (RUN / "complete.json").exists():
        raise ValueError("predictions_not_complete")
    complete = read_json(RUN / "complete.json")
    if complete.get("run_sha256") != run.get("run_sha256"):
        raise ValueError("run_binding_changed")
    for v in ("before", "after"):
        for c in run["case_ids"]:
            path = RUN / f"{v}-{c}.json"
            if complete["results"].get(f"{v}-{c}") != file_sha(path):
                raise ValueError("prediction_hash_changed")
    import pandas as pd

    manifest = read_json(TASKS / "manifest.json")
    dev = pd.read_parquet(DEV)
    test = pd.read_parquet(SEALED)
    isolation = audit_frames(manifest, dev, test)
    truths = {
        r.case_id: {"service": r.root_cause_service, "fault": r.fault, "system": r.system}
        for r in test.itertuples()
    }
    report = {
        "schema": "oncall.blind.successor.v1",
        "dataset_id": run["dataset_id"],
        "run_sha256": run["run_sha256"],
        "final_prediction_digest": digest(complete),
        "isolation": isolation,
        "n": len(truths),
        "model": "qwen-max",
        "production_eligible": False,
    }
    all_cases = {}
    for v in ("before", "after"):
        counts = Counter()
        tokens = 0
        states = Counter()
        confirmed = 0
        wrong = 0
        for c, truth in truths.items():
            p = read_prediction(v, c)
            states[p.get("status", "error")] += 1
            tokens += p.get("usage", {}).get("total_tokens") or 0
            proposed = match(p, truth)
            counts.update({k: int(x) for k, x in proposed.items()})
            conf = bool(p.get("confirmed"))
            confirmed += conf
            wrong += conf and not proposed["joint"]
            all_cases.setdefault(c, {})[v] = {
                "status": p.get("status", "error"),
                "proposal": proposed,
                "confirmed": conf,
            }
        report[v] = {
            "states": dict(states),
            "tokens": tokens,
            "proposal": {
                k: rate(counts[k], len(truths)) for k in ("service", "mechanism", "joint")
            },
            "confirmed": rate(confirmed, len(truths)),
            "wrong_confirmed": rate(wrong, confirmed),
        }
    counts = Counter()
    tokens = 0
    states = Counter()
    context_sources = Counter()
    context_available = True
    for c, truth in truths.items():
        p, source = read_context(c)
        if p is None:
            context_available = False
            break
        context_sources[source] += 1
        states[p.get("status", "error")] += 1
        tokens += p.get("usage", {}).get("total_tokens") or 0
        proposal = match(p, truth)
        counts.update({key: int(value) for key, value in proposal.items()})
        all_cases[c]["context"] = {
            "status": p.get("status", "error"),
            "proposal": proposal,
            "confirmed": bool(p.get("confirmed")),
        }
    if context_available:
        report["context"] = {
            "states": dict(states),
            "sources": dict(context_sources),
            "tokens": tokens,
            "proposal": {
                key: rate(counts[key], len(truths)) for key in ("service", "mechanism", "joint")
            },
        }
    report["paired"] = {}
    for k in ("service", "mechanism", "joint"):
        change = [
            int(x["after"]["proposal"][k]) - int(x["before"]["proposal"][k])
            for x in all_cases.values()
        ]
        report["paired"][k] = {
            "gained": change.count(1),
            "lost": change.count(-1),
            "delta_pp": 100 * sum(change) / len(change),
        }
        if context_available:
            context_change = [
                int(x["context"]["proposal"][k]) - int(x["before"]["proposal"][k])
                for x in all_cases.values()
            ]
            report.setdefault("context_paired", {})[k] = {
                "gained": context_change.count(1),
                "lost": context_change.count(-1),
                "delta_pp": 100 * sum(context_change) / len(context_change),
            }
    report["cases"] = all_cases
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--summary", type=Path)
    a = ap.parse_args()
    report = verify()
    path = RUN / "score.json"
    atomic_json_write(path, report)
    public = {k: v for k, v in report.items() if k not in {"cases"}}
    if a.summary:
        atomic_json_write(a.summary, public)
        print("SHA256", file_sha(a.summary))
    print(
        json.dumps(
            {k: report[k] for k in ("before", "after", "paired", "isolation")}, ensure_ascii=False
        )
    )


if __name__ == "__main__":
    main()
