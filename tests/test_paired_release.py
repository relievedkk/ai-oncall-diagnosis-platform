"""Cross-check the aggregate shipped to the browser. No private evaluation inputs."""

import hashlib
import json
from pathlib import Path

import pytest

from app.evaluation.paired_score import fault_breakdown

STATIC = Path(__file__).resolve().parents[1] / "static"


def test_breakdown_does_not_filter_errors_or_publish_identifiers():
    def one(ok, confirmed=False):
        return {"proposal": {"joint": ok}, "confirmed": confirmed}

    rows = {
        "a": {"before": one(False), "after": one(True, True)},
        "b": {"before": one(True), "after": one(False)},
    }
    answers = {"a": ("svc-a", "disk"), "b": ("svc-b", "disk")}
    assert fault_breakdown(rows, answers) == {
        "disk": {"total": 2, "before": 1, "after": 1, "confirmed": 1}
    }
    with pytest.raises(ValueError):
        fault_breakdown(rows, {"a": answers["a"]})
    with pytest.raises(ValueError):
        fault_breakdown(rows, {**answers, "a": ("svc-a", "other")})


def test_dashboard_and_aggregate_match():
    raw = (STATIC / "paired-accuracy-v1.json").read_bytes()
    js = (STATIC / "business.js").read_text(encoding="utf-8")
    assert hashlib.sha256(raw).hexdigest() in js
    report = json.loads(raw)
    assert report["production_eligible"] is False
    assert report["schema"] == "oncall.accuracy.paired.v1"
    for cohort, n in [("public", 34), ("telemetry", 54)]:
        data = report[cohort]
        assert data["model"] == "qwen-max"
        assert {"cases", "messages", "inputs", "labels", "history", "tokens"}.isdisjoint(data)
        for metric, paired in data["paired"].items():
            left, right = [data[v]["proposal"][metric] for v in ("before", "after")]
            assert left["d"] == right["d"] == n
            assert paired["gained"] - paired["lost"] == right["n"] - left["n"]
    t = report["telemetry"]
    groups = t["fault_groups"]
    assert len(groups) == 6 and {x["total"] for x in groups.values()} == {9}
    for v in ("before", "after"):
        assert sum(g[v] for g in groups.values()) == t[v]["proposal"]["joint"]["n"]
        assert t[v]["wrong_confirmed"]["d"] == t[v]["confirmed"]["n"]
    assert groups["cpu"]["confirmed"] == t["after"]["confirmed"]["n"]
    assert sum(g["confirmed"] for g in groups.values()) == groups["cpu"]["confirmed"]
    assert "wrong_confirmed" not in report["public"]["after"]
