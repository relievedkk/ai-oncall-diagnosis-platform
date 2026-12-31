"""Offline scoring. Verify the complete paired run before loading either answer set."""

import argparse
import hashlib
import json
import math
import re
from collections import Counter
from pathlib import Path

from app.agent.aiops.diagnostic_lead import investigation_lead
from app.evaluation import public_incidents
from app.evaluation.evidence_gate import apply_evidence_gate
from app.evaluation.field import strict_loads
from app.evaluation.paired_live import (
    ROOT,
    SIZES,
    VARIANTS,
    directory,
    file_hash,
    inputs,
    protocol,
    write_once,
)
from oncall_ops.public_candidate import digest

MANIFEST = "03315c2efccbb568c785c566f9008ca6b9e0329807e69a0e48b159061f171325"
ANSWERS = "703e1677942d984dd7c6b67f5affd1de95b2ce7bbda315101d079a99a9ab0e75"
HITS = ("component", "mechanism", "joint")
RATE = public_incidents._rate


def _possible(item, decode, prediction):
    """Reapply the server policy: the stored result must be reachable from a legal choice."""
    if "packet" not in item:
        if item.get("abstention_protocol"):
            keys = ["decision", "component", "mechanism", "confidence", "abstention_reason"]
            if item.get("enhanced_protocol"):
                keys += [
                    "component_confidence",
                    "mechanism_confidence",
                    "evidence_refs",
                    "missing_evidence",
                    "disconfirming_evidence",
                ]
            wire = {k: prediction[k] for k in keys}
        else:
            wire = {k: prediction[k] for k in HITS[:2]}
        return decode(item, wire) == prediction
    ids = (
        [None]
        if prediction["decision"] == "unknown"
        else [h["id"] for h in item["packet"].payload["hypotheses"]]
    )
    return any(
        decode(item, {"decision": prediction["decision"], "hypothesis_id": key}) == prediction
        for key in ids
    )


def verify(folder, dataset):
    base = folder / dataset
    complete = strict_loads((base / "complete.json").read_bytes())
    frozen = strict_loads((base / "frozen.json").read_bytes())
    abstention = bool(frozen.get("abstention_enabled"))
    enhanced = bool(frozen.get("enhanced_enabled"))
    try:
        items, decode = inputs(
            folder, dataset, abstention=abstention, enhanced=enhanced
        )
    except TypeError as exc:
        # Keep compatibility with isolated test doubles from the v1 scorer.
        if "abstention" not in str(exc):
            raise
        items, decode = inputs(folder, dataset)
    plan = protocol(
        dataset,
        items,
        "qwen-max",
        abstention=abstention,
        enhanced=enhanced,
    )
    if strict_loads((base / "frozen.json").read_bytes()) != plan:
        raise ValueError("Frozen inputs, program or protocol changed")
    fingerprint = digest(plan)
    hashes = {}
    rows = {}
    for v in VARIANTS:
        rows[v] = {}
        for item in items[v]:
            key = item["id"]
            name = f"{v}-{key}"
            path = base / f"{name}.json"
            binding = {"variant": v, "id": key, "protocol": fingerprint}
            if strict_loads(path.with_suffix(".attempt").read_bytes()) != binding:
                raise ValueError("Missing or mismatched reservation")
            raw = path.read_bytes()
            hashes[name] = hashlib.sha256(raw).hexdigest()
            r = strict_loads(raw)
            if (
                any(r[k] != value for k, value in binding.items())
                or r["input_digest"] != plan["input_hashes"][v][key]
                or r["state"] not in ("ok", "failed")
                or type(r["duration_ms"]) is not int
                or r["duration_ms"] < 0
            ):
                raise ValueError("Invalid response binding")
            if r["state"] == "ok":
                if (
                    r["provider_model"] != plan["model"]
                    or r["finish"] != "stop"
                    or not re.fullmatch("[a-f0-9]{64}", r["response_digest"])
                    or not all(
                        type(r[k]) is int and r[k] > 0 for k in ("input_tokens", "output_tokens")
                    )
                    or r["output_tokens"] > plan["output_limit"]
                    or type(r["prediction"]["confirmed"]) is not bool
                    or not _possible(item, decode, r["prediction"])
                ):
                    raise ValueError("Provider, usage or evidence contract invalid")
            elif "prediction" in r or not r.get("error_type"):
                raise ValueError("Invalid failed response")
            rows[v][key] = r
    if complete != {"protocol": fingerprint, "results": hashes}:
        raise ValueError("Incomplete or altered paired results")
    return rows, plan, items["before"], digest(complete)


def _truth(dataset, ids):
    if dataset == "public":
        _, _, targets = public_incidents.catalog()
        answers = {x["id"]: (x["component"], x["mechanism"]) for x in targets}
    else:
        from app.evaluation.rcaeval import Pilot

        tasks = ROOT / ".runtime/rcaeval/heldout-54-v1/tasks"
        labels = tasks.parent.with_name("heldout-54-v1-sealed") / "answers.parquet"
        if file_hash(tasks / "manifest.json") != MANIFEST or file_hash(labels) != ANSWERS:
            raise ValueError("Unverified telemetry reference")
        pilot = Pilot(tasks, answers_file=labels)
        answers = {}
        for key in pilot.ids:
            entry = pilot.truth(key)
            answers[key] = (entry["root_cause_service"], entry["fault"])
    if list(answers) != ids or not all(all(pair) for pair in answers.values()):
        raise ValueError("Invalid answer set")
    return answers


def _match(pair, pred, prefix=""):
    a, b = (pred.get(prefix + k) == y for k, y in zip(HITS[:2], pair, strict=True))
    return {"component": a, "mechanism": b, "joint": a and b}


def metrics(rows, answers, telemetry, items=None):
    cases = {}
    for key, pair in answers.items():
        r = rows[key]
        p = r.get("prediction", {})
        item = next((x for x in (items or []) if x["id"] == key), None)
        gated = apply_evidence_gate(item or {}, p) if not telemetry else p
        record = {
            "ok": r["state"] == "ok",
            "decision": p.get("decision", "failed"),
            "proposal": _match(pair, p),
            "confirmed": p.get("confirmed", False),
            "gated_decision": gated.get("decision", "failed"),
            "gated_proposal": _match(pair, gated),
            "gate_passed": bool(gated.get("gate_passed", False)),
            "confidence": p.get("confidence"),
        }
        if telemetry:
            record.update(
                candidate=_match(pair, p, "candidate_"),
                strict=_match(pair, p, "strict_"),
            )
        cases[key] = record
    n = len(answers)
    stats = {
        "execution": RATE(sum(x["ok"] for x in cases.values()), n),
        "decisions": dict(Counter(x["decision"] for x in cases.values())),
        "tokens": {
            k: sum(r.get(k) or 0 for r in rows.values()) for k in ("input_tokens", "output_tokens")
        },
        "p95_ms": sorted(r["duration_ms"] for r in rows.values())[math.ceil(0.95 * n) - 1],
    }
    for level in ("proposal", "candidate", "strict") if telemetry else ("proposal",):
        stats[level] = {k: RATE(sum(x[level][k] for x in cases.values()), n) for k in HITS}
    if not telemetry:
        stats["gated_proposal"] = {
            k: RATE(sum(x["gated_proposal"][k] for x in cases.values()), n) for k in HITS
        }
    if telemetry:
        issued = [x for x in cases.values() if x["confirmed"]]
        stats["confirmed"] = RATE(len(issued), n)
        stats["wrong_confirmed"] = RATE(sum(not x["strict"]["joint"] for x in issued), len(issued))
    else:
        answered = [x for x in cases.values() if x["decision"] == "diagnose"]
        gated = [x for x in cases.values() if x["gated_decision"] == "diagnose"]
        stats["answered"] = RATE(len(answered), n)
        stats["abstentions"] = RATE(sum(x["decision"] == "abstain" for x in cases.values()), n)
        stats["precision_at_coverage"] = RATE(
            sum(x["proposal"]["joint"] for x in answered), len(answered)
        )
        stats["wrong_answered"] = RATE(
            sum(not x["proposal"]["joint"] for x in answered), len(answered)
        )
        stats["evidence_gate"] = {
            "answered": RATE(len(gated), n),
            "precision_at_coverage": RATE(
                sum(x["gated_proposal"]["joint"] for x in gated), len(gated)
            ),
            "wrong_answered": RATE(
                sum(not x["gated_proposal"]["joint"] for x in gated), len(gated)
            ),
            "passed": sum(x["gate_passed"] for x in cases.values()),
        }
        confidence_values = [
            x["confidence"] for x in answered if isinstance(x["confidence"], (int, float))
        ]
        if confidence_values:
            stats["confidence_calibration"] = {
                "brier": sum(
                    (value - int(x["proposal"]["joint"])) ** 2
                    for value, x in zip(confidence_values, answered, strict=False)
                )
                / len(confidence_values),
                "ece": _ece(answered),
                "answered_count": len(confidence_values),
            }
        else:
            stats["confidence_calibration"] = {"brier": None, "ece": None, "answered_count": 0}
        stats["confidence"] = {
            "answered_mean": (
                sum(rows[key]["prediction"].get("confidence", 0.0) for key, x in cases.items() if x["decision"] == "diagnose")
                / len(answered)
                if answered
                else None
            ),
            "abstained_mean": (
                sum(rows[key]["prediction"].get("confidence", 0.0) for key, x in cases.items() if x["decision"] == "abstain")
                / max(1, sum(x["decision"] == "abstain" for x in cases.values()))
                if any(x["decision"] == "abstain" for x in cases.values())
                else None
            ),
        }
    return stats, cases


def _ece(cases, bins=5):
    rows = [x for x in cases if isinstance(x.get("confidence"), (int, float))]
    if not rows:
        return None
    total = len(rows)
    result = 0.0
    for index in range(bins):
        low, high = index / bins, (index + 1) / bins
        bucket = [x for x in rows if low <= x["confidence"] < high or (index == bins - 1 and x["confidence"] == high)]
        if not bucket:
            continue
        result += len(bucket) / total * abs(
            sum(x["confidence"] for x in bucket) / len(bucket)
            - sum(int(x["proposal"]["joint"]) for x in bucket) / len(bucket)
        )
    return result


def gates(stats, targets):
    measures = [stats["proposal"][k] for k in HITS] + [stats["wrong_confirmed"], stats["execution"]]
    out = {}
    for i, (name, m, goal) in enumerate(
        zip((*HITS, "wrong_confirmed", "execution"), measures, targets, strict=True)
    ):
        rate = m["rate"]
        out[name] = {
            "target": goal,
            "pass": None if rate is None else (rate <= goal if i == 3 else rate >= goal),
        }
    return out


def _crosscheck_public(rows, stats, items=None):
    _, _, targets = public_incidents.catalog()
    submission = public_incidents.template(public_incidents.questions(targets))
    for x in submission["cases"]:
        r = rows[x["id"]]
        if r["state"] == "ok":
            prediction = apply_evidence_gate(
                next((item for item in (items or []) if item["id"] == x["id"]), {}),
                r["prediction"],
            )
            if prediction.get("decision") == "abstain":
                x.update(status="abstained", component=None, mechanism=None)
            else:
                x.update(status="diagnosed", **{k: prediction[k] for k in HITS[:2]})
        else:
            x["status"] = "failed"
    ref = public_incidents.evaluate(submission)["summary"]
    enhanced = any(item.get("enhanced_protocol") for item in (items or []))
    expected_stats = stats.get("gated_proposal") if enhanced else stats["proposal"]
    for k, alias in zip(HITS, ("component_hit", "mechanism_hit", "exact"), strict=True):
        if expected_stats[k] != ref[alias]:
            raise ValueError("Public scorer disagreement")
    stats["wrong_forced_choice"] = ref["wrong_diagnosis"]
    stats["public_summary"] = {
        "diagnosed": ref["diagnosed"],
        "abstained": ref["abstained"],
        "coverage": ref["coverage"],
        "precision_at_coverage": ref["precision_at_coverage"],
        "wrong_diagnosis": ref["wrong_diagnosis"],
    }


def ceiling(items, answers):
    """Oracle recall: how often was a correct option available before the model ran?"""
    counts = Counter()
    for item in items:
        payload = item["packet"].payload
        truth = answers[item["id"]]
        for level, field in (
            ("any", None),
            ("candidate", "candidate_supported"),
            ("strict", "eligible"),
        ):
            options = []
            for h in payload["hypotheses"]:
                service = payload["services"][h["service"]]
                if field and not (
                    h.get(field, h["eligible"]) and service["independently_supported"]
                ):
                    continue
                options.append(
                    _match(truth, {"component": service["name"], "mechanism": h["fault"]})
                )
            for k in HITS:
                counts[level, k] += any(opt[k] for opt in options)
    return {
        level: {k: RATE(counts[level, k], len(items)) for k in HITS}
        for level in ("any", "candidate", "strict")
    }


def evaluate_leads(items, rows, answers, cases):
    out = {}
    for mode in ("retrieval", "reviewed"):
        totals, votes = Counter(), Counter()
        for item in items:
            key = item["id"]
            p = rows[key].get("prediction") if mode == "reviewed" else {"decision": "unknown"}
            lead = None
            if p:
                lead = investigation_lead(
                    item["packet"],
                    service=p.get("component"),
                    fault=p.get("mechanism"),
                    decision=p["decision"],
                )
            votes[lead["review"] if lead else "unavailable"] += 1
            hits = _match(
                answers[key],
                {"component": lead["service"], "mechanism": lead["fault"]} if lead else {},
            )
            cases[key][mode] = hits
            totals.update(hits)
        out[mode] = {k: RATE(totals[k], len(items)) for k in HITS}
        out[mode]["review"] = dict(votes)
    return out


def score(verified):
    rows, plan, items, result_digest = verified
    telemetry = plan["dataset"] == "telemetry"
    answers = _truth(plan["dataset"], plan["ids"])
    report = {"protocol": digest(plan), "result_digest": result_digest, "model": plan["model"]}
    cases = {key: {} for key in answers}
    for v in VARIANTS:
        stats, records = metrics(rows[v], answers, telemetry, items if not telemetry else None)
        if telemetry:
            stats["goals"] = gates(stats, plan["targets"])
        else:
            _crosscheck_public(rows[v], stats, items)
        report[v] = stats
        for key, record in records.items():
            cases[key][v] = record
    report["paired"] = {}
    for k in HITS:
        changes = [
            int(r["after"]["proposal"][k]) - int(r["before"]["proposal"][k]) for r in cases.values()
        ]
        report["paired"][k] = {
            "gained": changes.count(1),
            "lost": changes.count(-1),
            "delta_pp": 100 * sum(changes) / len(changes),
        }
    if telemetry:
        report["available_options"] = ceiling(items, answers)
        report["investigation_only"] = evaluate_leads(items, rows["after"], answers, cases)
    report["cases"] = cases
    return report


def fault_breakdown(cases, answers):
    """Publish counts only, with the same denominators for the two arms."""
    if cases.keys() != answers.keys():
        raise ValueError("Mismatched group membership")
    counts = {}
    for key, (_, fault) in answers.items():
        if fault not in {"cpu", "mem", "delay", "loss", "socket", "disk"}:
            raise ValueError("Unknown reference class")
        group = counts.setdefault(fault, {"total": 0, "before": 0, "after": 0, "confirmed": 0})
        group["total"] += 1
        for v in VARIANTS:
            group[v] += int(cases[key][v]["proposal"]["joint"])
        group["confirmed"] += int(cases[key]["after"]["confirmed"])
    return counts


def public_summary(results):
    """Omit individual examples, answer keys and private provider data."""
    datasets = {}
    for name in SIZES:
        report = results[name]
        summary = {
            k: report[k] for k in ("protocol", "result_digest", "model", "paired", *VARIANTS)
        }
        if name == "telemetry":
            answers = _truth(name, sorted(report["cases"]))
            summary.update(
                investigation_only=report["investigation_only"],
                available_options=report["available_options"],
                fault_groups=fault_breakdown(report["cases"], answers),
            )
        datasets[name] = summary
    return {"schema": "oncall.accuracy.paired.v1", "production_eligible": False, **datasets}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", required=True)
    parser.add_argument("--summary", type=Path, help="Create or verify an aggregate JSON report")
    args = parser.parse_args()
    folder = directory(args.run)
    verified = {k: verify(folder, k) for k in SIZES}
    results = {k: score(v) for k, v in verified.items()}
    path = folder / "score.json"
    if not path.exists():
        write_once(path, results)
    if strict_loads(path.read_bytes()) != results:
        raise ValueError("Existing score differs")
    if args.summary is not None:
        report = public_summary(results)
        if not args.summary.exists():
            write_once(args.summary, report)
        if strict_loads(args.summary.read_bytes()) != report:
            raise ValueError("Aggregate report differs")
        print("SHA256", file_hash(args.summary))
    for k, report in results.items():
        print(k, json.dumps(report["paired"]), report["result_digest"])


if __name__ == "__main__":
    main()
