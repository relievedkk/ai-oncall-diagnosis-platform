"""Paired evaluation invariants against fabricated inputs, provider receipts and labels."""

import json
import sys
from types import SimpleNamespace

import pytest

from app.evaluation import paired_score as scoring
from app.evaluation.paired_public import decode_public

GOALS = [0.90, 0.85, 0.80, 0.05, 0.99]


def put(path, data):
    path.write_text(json.dumps(data), encoding="utf8")


def get(path):
    return json.loads(path.read_bytes())


@pytest.fixture
def run(tmp_path, monkeypatch):
    """Generate only two fake questions and legitimate paired receipts in a fresh folder."""
    monkeypatch.setattr(
        scoring.public_incidents, "catalog", lambda: pytest.fail("unexpected truth read")
    )
    monkeypatch.setitem(scoring.SIZES, "public", 2)
    monkeypatch.setattr(scoring, "_truth", lambda *_: pytest.fail("truth during verification"))
    items = {
        variant: [
            {
                "id": key,
                "labels": ({"cache": "Cache"}, {"query": "Query"}),
                "messages": [{"role": "user", "content": variant + "-" + key}],
            }
            for key in ("a", "b")
        ]
        for variant in scoring.VARIANTS
    }
    monkeypatch.setattr(scoring, "inputs", lambda *_: (items, decode_public))
    plan = scoring.protocol("public", items, "qwen-max")
    folder = tmp_path / "public"
    folder.mkdir()
    put(folder / "frozen.json", plan)
    complete = {"protocol": scoring.digest(plan), "results": {}}
    for variant, cases in items.items():
        for item in cases:
            name = f"{variant}-{item['id']}"
            path = folder / (name + ".json")
            binding = {"variant": variant, "id": item["id"], "protocol": complete["protocol"]}
            put(path.with_suffix(".attempt"), binding)
            row = {
                **binding,
                "input_digest": scoring.digest(item["messages"]),
                "duration_ms": 100,
                "state": "ok",
                "provider_model": "qwen-max",
                "finish": "stop",
                "input_tokens": 20,
                "output_tokens": 7,
                "response_digest": "a" * 64,
                "prediction": decode_public(item, {"component": "cache", "mechanism": "query"}),
            }
            if name == "before-b":
                row.update(state="failed", error_type="TimeoutError")
                del row["prediction"]
            put(path, row)
            complete["results"][name] = scoring.file_hash(path)
    put(folder / "complete.json", complete)
    return folder


def test_verify_before_scoring_preserves_failures_and_input_order(run):
    rows, plan, items, fingerprint = scoring.verify(run.parent, "public")
    assert [item["id"] for item in items] == plan["ids"] == ["a", "b"]
    assert fingerprint == scoring.digest(get(run / "complete.json"))
    assert rows["before"]["b"]["state"] == "failed"
    assert all(not r["prediction"]["confirmed"] for r in rows["after"].values())


def test_both_batches_must_be_complete_before_opening_labels(tmp_path, monkeypatch):
    visited = []

    def audit(folder, dataset):
        assert folder == tmp_path
        visited.append(dataset)
        if len(visited) == 2:
            raise ValueError("fake incomplete batch")
        return object()

    monkeypatch.setattr(sys, "argv", ["paired_score", "--run", "test"])
    monkeypatch.setattr(scoring, "directory", lambda _: tmp_path)
    monkeypatch.setattr(scoring, "verify", audit)
    monkeypatch.setattr(scoring, "score", lambda _: pytest.fail("premature score"))
    with pytest.raises(ValueError, match="fake incomplete"):
        scoring.main()
    assert set(visited) == {"public", "telemetry"}
    assert not (tmp_path / "score.json").exists()


@pytest.mark.parametrize("ids", [["x"], ["y", "x"], ["x", "y", "z"]])
def test_labels_must_match_frozen_order_and_denominator(monkeypatch, ids):
    data = [{"id": k, "component": "a", "mechanism": "b"} for k in ("x", "y")]
    monkeypatch.setattr(scoring.public_incidents, "catalog", lambda: ({}, [], data))
    with pytest.raises(ValueError):
        scoring._truth("public", ids)


@pytest.mark.parametrize(
    ("artifact", "field", "value"),
    [
        ("frozen.json", "denominator", 1),
        ("frozen.json", "model", "other"),
        ("before-b.attempt", "id", "a"),
        ("after-a.attempt", "variant", "before"),
        ("after-b.attempt", "protocol", "mismatch"),
        ("complete.json", "results", {}),
        ("complete.json", "protocol", "mismatch"),
        ("before-a.json", "duration_ms", 111),
    ],
)
def test_receipts_plan_or_file_hash_mismatch_fails_before_answer_read(run, artifact, field, value):
    path = run / artifact
    put(path, {**get(path), field: value})
    with pytest.raises(ValueError):
        scoring.verify(run.parent, "public")


@pytest.mark.parametrize(
    "override",
    [
        {"variant": "before"},
        {"id": "a"},
        {"protocol": "different"},
        {"input_digest": "e" * 64},
        {"state": "partial"},
        {"provider_model": "other"},
        {"finish": "length"},
        {"response_digest": "short"},
        {"duration_ms": True},
        {"duration_ms": -1},
        {"input_tokens": False},
        {"output_tokens": 0},
        {"output_tokens": 129},
        {"state": "failed", "error_type": "TimeoutError"},
        {
            "prediction": {
                "component": "cache",
                "mechanism": "query",
                "confirmed": True,
                "decision": "candidate",
            }
        },
        {
            "prediction": {
                "component": "other",
                "mechanism": "query",
                "confirmed": False,
                "decision": "candidate",
            }
        },
    ],
)
def test_rehashing_illegal_response_does_not_bypass_verification(run, override):
    path = run / "after-b.json"
    put(path, {**get(path), **override})
    complete = get(run / "complete.json")
    complete["results"]["after-b"] = scoring.file_hash(path)
    put(run / "complete.json", complete)
    with pytest.raises(ValueError):
        scoring.verify(run.parent, "public")


def result(service=None, fault=None, confirmed=False):
    return {
        "state": "ok",
        "duration_ms": 10,
        "input_tokens": 2,
        "output_tokens": 1,
        "prediction": {
            "decision": "candidate" if fault else "service_only" if service else "unknown",
            "component": service,
            "mechanism": fault,
            "confirmed": confirmed,
            "candidate_component": service,
            "candidate_mechanism": fault,
            "strict_component": service if confirmed else None,
            "strict_mechanism": fault if confirmed else None,
        },
    }


def test_denominators_for_failure_abstention_and_wrong_confirmations():
    rows = {
        "correct": result("worker", "cpu", True),
        "incorrect": result("worker", "mem", True),
        "tentative": result("worker", "cpu"),
        "service": result("worker"),
        "abstain": result(),
        "failure": {"state": "failed", "duration_ms": 300, "input_tokens": 7},
    }
    answers = dict.fromkeys(rows, ("worker", "cpu"))
    stats, cases = scoring.metrics(rows, answers, telemetry=True)
    assert stats["execution"] == scoring.RATE(5, 6)
    assert stats["confirmed"] == scoring.RATE(2, 6)
    assert stats["wrong_confirmed"] == scoring.RATE(1, 2)
    assert stats["proposal"]["component"] == scoring.RATE(4, 6)
    assert stats["candidate"]["mechanism"] == scoring.RATE(2, 6)
    assert stats["strict"]["joint"] == scoring.RATE(1, 6)
    assert cases["tentative"]["proposal"]["joint"] and not cases["tentative"]["strict"]["joint"]
    assert cases["abstain"]["decision"] == "unknown" and cases["failure"]["decision"] == "failed"
    assert stats["tokens"] == {"input_tokens": 17, "output_tokens": 5}
    assert stats["p95_ms"] == 300
    assert scoring.gates(stats, GOALS)["wrong_confirmed"]["pass"] is False


def test_no_confirmation_is_not_a_zero_error_rate():
    stats, _ = scoring.metrics({"a": result("worker", "cpu")}, {"a": ("worker", "cpu")}, True)
    assert stats["wrong_confirmed"] == scoring.RATE(0, 0)
    assert stats["wrong_confirmed"]["rate"] is None
    assert stats["strict"]["joint"]["n"] == 0
    assert scoring.gates(stats, GOALS)["wrong_confirmed"]["pass"] is None


def test_inclusive_thresholds_and_inverted_error_target():
    hits = {k: scoring.RATE(n, 100) for k, n in zip(scoring.HITS, (90, 85, 80), strict=True)}
    stats = {
        "proposal": hits,
        "strict": hits,
        "wrong_confirmed": scoring.RATE(1, 20),
        "execution": scoring.RATE(99, 100),
    }
    assert all(g["pass"] for g in scoring.gates(stats, GOALS).values())
    stats.update(wrong_confirmed=scoring.RATE(1, 19), execution=scoring.RATE(98, 100))
    verdict = scoring.gates(stats, GOALS)
    assert not verdict["wrong_confirmed"]["pass"] and not verdict["execution"]["pass"]


def fixture_item(key, localized=True):
    options = [
        {
            "service": "x",
            "fault": "cpu",
            "retrieval_score": 1.0,
            "eligible": False,
            "candidate_supported": True,
            "id": "hx",
            "support": ["m1"],
            "opposition": [],
            "contrast": [],
            "gaps": [],
        },
        {
            "service": "y",
            "fault": "mem",
            "retrieval_score": 0.7,
            "eligible": True,
            "candidate_supported": True,
            "id": "hy",
            "support": ["m2"],
            "opposition": [],
            "contrast": [],
            "gaps": [],
        },
    ]
    packet = SimpleNamespace(
        payload={
            "services": {
                "x": {"name": "gateway", "independently_supported": localized},
                "y": {"name": "worker", "independently_supported": True},
            },
            "hypotheses": options,
        }
    )
    return {"id": key, "packet": packet}


def test_service_and_mechanism_in_distinct_hypotheses_are_not_a_joint_hit():
    items = [fixture_item("a"), fixture_item("b", False), fixture_item("c")]
    truth = {"a": ("gateway", "cpu"), "b": ("gateway", "cpu"), "c": ("gateway", "mem")}
    ceiling = scoring.ceiling(items, truth)
    assert ceiling["any"]["component"]["n"] == ceiling["any"]["mechanism"]["n"] == 3
    assert ceiling["any"]["joint"]["n"] == 2
    assert ceiling["candidate"]["joint"]["n"] == 1
    assert ceiling["strict"]["joint"]["n"] == 0


def test_paired_gains_losses_and_investigation_do_not_change_strict_scoring(monkeypatch):
    items = [fixture_item(k) for k in "abc"]
    answers = dict.fromkeys("abc", ("worker", "mem"))
    monkeypatch.setattr(scoring, "_truth", lambda *args: answers)
    rows = {
        "before": {"a": result("worker", "mem", True), "b": result(), "c": result()},
        "after": {"a": result(), "b": result("worker", "mem"), "c": result("worker", "mem", True)},
    }
    plan = {"dataset": "telemetry", "model": "synthetic", "ids": list("abc"), "targets": GOALS}
    report = scoring.score((rows, plan, items, "digest"))
    assert report["paired"]["joint"] == {"gained": 2, "lost": 1, "delta_pp": pytest.approx(100 / 3)}
    assert report["after"]["proposal"]["joint"] == scoring.RATE(2, 3)
    assert report["after"]["strict"]["joint"] == scoring.RATE(1, 3)
    assert report["investigation_only"]["retrieval"]["joint"] == scoring.RATE(0, 3)
    assert report["investigation_only"]["reviewed"]["joint"] == scoring.RATE(2, 3)


def test_telemetry_choices_cannot_assert_a_new_confirmation():
    item = fixture_item("a")
    legal = {"decision": "candidate", "component": "worker", "mechanism": "mem", "confirmed": False}

    def decoder(_item, wire):
        return legal if wire == {"decision": "candidate", "hypothesis_id": "hy"} else {}

    assert scoring._possible(item, decoder, legal)
    assert not scoring._possible(item, decoder, {**legal, "confirmed": True})
    assert not scoring._possible(item, decoder, {**legal, "mechanism": "disk"})


def test_public_combined_score_crosschecks_forced_choice_errors(monkeypatch):
    references = [
        {
            "id": "history",
            "surfaces": ["x"],
            "signals": [],
            "symptom": "demo",
            "component": "cache",
            "mechanism": "query",
        }
    ]
    targets = [
        {**references[0], "id": k, "date": f"2024-01-0{i}", "url": "local"}
        for i, k in enumerate("abc", 1)
    ]
    monkeypatch.setattr(
        scoring.public_incidents,
        "catalog",
        lambda: ({"publisher": "example", "cutoff": "2024-01-01"}, references, targets),
    )
    rows = {
        "a": result("cache", "query"),
        "b": result("cache", "software"),
        "c": {"state": "failed", "duration_ms": 2},
    }
    stats, _ = scoring.metrics(rows, dict.fromkeys("abc", ("cache", "query")), False)
    scoring._crosscheck_public(rows, stats)
    assert stats["wrong_forced_choice"] == scoring.RATE(1, 2)
    assert "wrong_confirmed" not in stats
    stats["proposal"]["component"] = scoring.RATE(1, 3)
    with pytest.raises(ValueError, match="disagreement"):
        scoring._crosscheck_public(rows, stats)
