"""Synthetic protocol fixtures, never counted as production measurements."""

import json
import math
from copy import deepcopy
from pathlib import Path

import pytest

from app.evaluation.field import (
    FieldError,
    build_dataset,
    compare,
    strict_loads,
    template,
    valid_label,
)
from app.evaluation.field_cli import main


def row(i=1, **overrides):
    return {
        "case_id": f"{i:032x}",
        "service": "gateway",
        "alert_name": "网关请求异常",
        "severity": "critical",
        "evidence": [
            {"kind": "metric", "service": "cache", "range": [0, 2.75], "state": "observed"}
        ],
        "finding": "confirmed",
        "actual_service": "orders",
        "actual_fault": "pool",
        "status": "completed",
        "complete": True,
        "predicted_service": "ORDERS",
        "predicted_fault": "pool",
        "outcome": "diagnosed",
        "latency_ms": 230,
        "candidates": ["worker"],
        **overrides,
    }


def dataset(rows=None):
    return build_dataset([row()] if rows is None else rows, environment="staging", batch_id="run-1")


def score(data, candidate):
    return compare(data["questions"], data["answers"], data["baseline"], candidate)


def candidate_for(data):
    result = template(data["questions"])
    result["cases"] = deepcopy(data["baseline"]["cases"])
    return result


def test_blind_copy_has_no_answer_hash_free_text_or_raw_evidence():
    first = row()
    first["evidence"][0].update(
        {
            "source": "private-log",
            "at": "2025",
            "ref": "private-ref",
            "instance": "pod-private",
            "payload": {"raw": "private log"},
        }
    )
    first["evidence"].append(
        {"kind": "log", "state": "observed", "range": [25, 42], "service": "opaque:password"}
    )
    frozen = dataset([first])
    shared = frozen["questions"]
    second = dataset([dict(first, actual_fault="memory", predicted_service="analytics")])
    assert shared == second["questions"]
    assert frozen["answers"]["digest"] != second["answers"]["digest"]
    text = json.dumps([shared, template(shared)]).lower()
    for marker in (
        "finding",
        "orders",
        "pool",
        "private",
        "actual_service",
        "2025",
        "password",
        "worker",
        "baseline_digest",
    ):
        assert marker not in text
    first["evidence"][0]["range"][0] = 12
    first["candidates"].clear()
    case = shared["cases"][0]
    assert case["alert_name"] == "网关请求异常"
    assert case["evidence"][0]["range"] == [0, 2.75]
    assert case["evidence"][1]["range"] is None
    assert frozen["baseline"]["cases"][0]["candidates"] == ["worker"]


@pytest.mark.parametrize("metric", ["cpu", "latency_p95", None, "private-expression"])
def test_observations_carry_known_metric_codes_only(metric):
    case = row()
    case["evidence"][0]["metric"] = metric
    result = dataset([case])
    assert result["questions"]["cases"][0]["evidence"][0].get("metric") == (
        metric if metric in ("cpu", "latency_p95") else None
    )
    assert template(result["questions"])["cases"][0]["status"] == "missing"


def test_scoring_keeps_missing_failures_unresolved_and_wrong_diagnoses():
    data = dataset(
        [
            row(1, predicted_fault="cpu"),
            row(2, finding="unknown"),
            row(3, finding="false_alarm"),
            row(4, status="failed", complete=False, outcome="", latency_ms=None),
            row(5, predicted_service="worker", candidates=["Orders"]),
            row(6),
        ]
    )
    before = data["summary"]
    assert (before["total"], before["confirmed"], before["unknown"], before["false_alarm"]) == (
        6,
        4,
        1,
        1,
    )
    assert before["service_hit"] == {"n": 2, "d": 4, "rate": 0.5}
    assert before["fault_hit"] == {"n": 1, "d": 4, "rate": 0.25}
    assert before["wrong_diagnosis"] == {"n": 3, "d": 4, "rate": 0.75}
    assert before["candidate_hit"]["n"] == 3
    assert before["latency_ms"]["n"] == 5
    assert before["gate"]["state"] == "insufficient"
    candidate = template(data["questions"])
    cases = candidate["cases"]
    cases[0].update(
        status="completed",
        outcome="diagnosed",
        complete=True,
        predicted_service="orders",
        predicted_fault="POOL",
        latency_ms=100,
    )
    cases[1].update(status="completed", outcome="no_active_alerts", latency_ms=200)
    cases[2].update(status="completed", outcome="false_alarm", latency_ms=300)
    cases[3].update(status="dead_lettered", latency_ms=400)
    cases.pop()
    cases.reverse()
    comparison = score(data, candidate)
    assert comparison["baseline"] == before
    after = comparison["candidate"]
    assert after["total"] == 6 and after["submitted"] == 4 and after["missing"] == 2
    assert after["failed"] == 1 and after["abstained"] == 1 and after["diagnosed"] == 1
    assert after["service_hit"] == {"n": 1, "d": 4, "rate": 0.25}
    assert after["false_alarm_hit"] == {"n": 1, "d": 1, "rate": 1}
    assert after["wrong_diagnosis"] == {"n": 0, "d": 1, "rate": 0}
    assert after["latency_ms"] == {"n": 4, "p50": 200, "p95": 400, "p99": 400}
    assert comparison["paired"] == {"improved": 2, "regressed": 1, "unchanged": 2}
    assert comparison["cases"][1]["change"] == "unscorable"


def test_unknown_or_no_alerts_cannot_be_scored_as_alarm_rejection():
    data = dataset([row(1, finding="unknown"), row(2, finding="false_alarm")])
    attempt = template(data["questions"])
    attempt["cases"][1].update(status="completed", outcome="no_active_alerts")
    report = score(data, attempt)["candidate"]
    assert report["service_hit"]["rate"] is None
    assert report["wrong_diagnosis"]["rate"] is None
    assert report["latency_ms"]["p95"] is None
    assert report["false_alarm_hit"]["rate"] == 0
    assert report["gate"]["state"] == "insufficient"
    assert not data["answers"]["cases"][0]["actual_service"]


def test_gate_prevents_passing_by_abstention_or_sampling():
    rows = [row(i) for i in range(30)]
    data = dataset(rows)
    assert dataset(list(reversed(rows))) == data
    assert data["summary"]["gate"] == {"state": "pass", "reasons": []}
    candidate = candidate_for(data)
    del candidate["cases"][0]
    assert score(data, candidate)["candidate"]["gate"] == {
        "state": "fail",
        "reasons": ["missing_predictions"],
    }
    candidate["cases"].clear()
    report = score(data, candidate)["candidate"]
    assert report["missing"] == 30 and report["fault_hit"]["rate"] == 0
    assert report["gate"]["state"] == "fail"
    for i in range(4):
        rows[i]["predicted_fault"] = "another"
    assert dataset(rows)["summary"]["gate"]["reasons"] == [
        "wrong_diagnosis_above_10pct_or_undefined"
    ]
    too_many_unknown = [row(i + 30, finding="unknown") for i in range(20)]
    assert (
        "label_coverage_below_80pct"
        in dataset(rows + too_many_unknown)["summary"]["gate"]["reasons"]
    )


@pytest.mark.parametrize(
    "tag",
    [
        "",
        "Unknown",
        "未知",
        "service password=secret",
        "blocked\ntitle",
        "token-abc",
        "10.50.14.7",
        "x" * 129,
        "Authorization:Bearer",
        "https://user@example",
        "否.密钥",
    ],
)
def test_invalid_labels_cannot_escape_into_questions_or_answers(tag):
    assert not valid_label(tag)
    data = dataset([row(alert_name=tag, predicted_fault=tag, candidates=[tag])])
    assert data["questions"]["cases"][0]["alert_name"] is None
    assert not data["baseline"]["cases"][0]["complete"]
    assert data["summary"]["abstained"] == 1
    with pytest.raises(FieldError):
        dataset([row(actual_service=tag)])


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [row(), row()],
        [row(i) for i in range(501)],
        [row(case_id="bad")],
        [row(unexpected="private")],
        [row(evidence=[{"kind": "metric", "state": "observed", "range": [0, math.inf]}])],
        [row(latency_ms=True)],
        [row(status="running")],
        [row(complete=1)],
    ],
)
def test_frozen_input_is_closed_and_bounded(rows):
    with pytest.raises(FieldError):
        dataset(rows)


@pytest.mark.parametrize("name", ["questions", "answers", "baseline"])
def test_frozen_digest_and_exact_cohort_are_enforced(name):
    data = dataset([row(1), row(2)])
    candidate = candidate_for(data)
    data[name]["cases"].pop()
    with pytest.raises(FieldError):
        score(data, candidate)


@pytest.mark.parametrize(
    "change",
    [
        {"case_id": "0" * 32},
        {"actual_fault": "private"},
        {"latency_ms": True},
        {"latency_ms": -1},
        {"predicted_service": "name with password"},
        {"predicted_fault": None},
        {"status": "failed"},
        {"status": "missing"},
        {"outcome": "false_alarm"},
        {"complete": 1},
        {"candidates": ["a"] * 17},
    ],
)
def test_invalid_predictions_fail_with_no_untrusted_text_echo(change):
    data = dataset()
    candidate = candidate_for(data)
    candidate["cases"][0].update(change)
    with pytest.raises(FieldError) as exc:
        score(data, candidate)
    assert "private" not in str(exc.value) and "password" not in str(exc.value)


def test_mismatched_batches_and_duplicate_submissions():
    data = dataset()
    candidate = candidate_for(data)
    with pytest.raises(FieldError):
        score(data, dict(candidate, cases=candidate["cases"] * 2))
    for change in (
        {"questions_digest": "bad"},
        {"batch_id": "run-2"},
        {"schema": "bad"},
        {"environment": "production"},
    ):
        with pytest.raises(FieldError):
            score(data, candidate | change)
    private = dataset([row(predicted_fault="memory")])
    with pytest.raises(FieldError):
        score(data | {"answers": private["answers"]}, candidate)
    with pytest.raises(FieldError):
        build_dataset([row()], environment="synthetic", batch_id="unverified")


@pytest.mark.parametrize(
    "raw",
    [
        b"not-json",
        b'{"a":1,"a":2}',
        b'{"a":{"b":1,"b":1}}',
        b'{"n":NaN}',
        b'{"n":1e9999}',
        b'{"x":-Infinity}',
        b"[]",
        b"\xff",
        b"[" * 3000 + b"]" * 3000,
    ],
)
def test_upload_invalid_json(raw):
    with pytest.raises(FieldError):
        strict_loads(raw)


@pytest.mark.parametrize(("size", "submit", "rc"), [(30, True, 0), (30, False, 1), (1, True, 3)])
def test_cli_templates_compare_without_overwrite(tmp_path: Path, size, submit, rc, capsys):
    data = dataset([row(i) for i in range(size)])
    for key in ("questions", "baseline", "answers"):
        (tmp_path / key).write_text(json.dumps(data[key]), encoding="utf8")
    public = ["--questions", str(tmp_path / "questions")]
    candidate = tmp_path / "candidate"
    assert main(["template", *public, "--output", str(candidate)]) == 0
    assert strict_loads(candidate.read_bytes()) == template(data["questions"])
    if submit:
        candidate.write_text(json.dumps(candidate_for(data)), encoding="utf8")
    out = tmp_path / "report"
    args = [
        "compare",
        *public,
        "--candidate",
        str(candidate),
        "--baseline",
        str(tmp_path / "baseline"),
        "--answers",
        str(tmp_path / "answers"),
        "--output",
        str(out),
    ]
    assert main([*args, "--answers-digest", "unexpected"]) == 2
    assert not out.exists()
    assert main([*args, "--answers-digest", data["answers"]["digest"]]) == rc
    saved = out.read_bytes()
    assert strict_loads(saved)["candidate"]["submitted"] == (size if submit else 0)
    assert main(args) == 2 and out.read_bytes() == saved
    assert "orders" not in capsys.readouterr().out
