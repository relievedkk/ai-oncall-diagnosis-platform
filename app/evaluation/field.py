"""Offline, versioned evaluation over adjudicated incidents. No deployment imports or IO."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from typing import Any

MAX_CASES = 500
MIN_CONFIRMED = 30
MAX_BYTES = 32 * 1024 * 1024
_LABEL = re.compile(r"[A-Za-z0-9\u3400-\u9fff][A-Za-z0-9\u3400-\u9fff_.:-]{0,127}")
_UNSAFE = re.compile(
    r"password|passwd|api[_.-]?key|secret|authorization|bearer|access[_.-]?key|"
    r"private[_.-]?key|cookie|token|密码|密钥|凭据|令牌|^sk-|^AKIA|^eyJ|[a-f0-9]{32}|[0-9]{11}|"
    r"(?:^|[_.:-])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?:$|[_.:-])",
    re.I,
)
_UNKNOWN = {"none", "null", "unknown", "未知", "不确定", "未确定", "manual"}
_TERMINAL = {"completed", "failed", "interrupted", "dead_lettered"}
_OUTCOMES = {
    "diagnosed",
    "false_alarm",
    "insufficient_evidence",
    "legacy_unverified",
    "budget_exhausted",
    "dependency_failed",
    "no_active_alerts",
}
_PREDICTION = {
    "case_id",
    "status",
    "outcome",
    "predicted_service",
    "predicted_fault",
    "complete",
    "candidates",
    "latency_ms",
}
_ANSWER = {"case_id", "finding", "actual_service", "actual_fault"}
_ROW = _PREDICTION | _ANSWER | {"service", "alert_name", "severity", "evidence"}
_BASE = {"schema", "batch_id", "environment", "cases"}
_SEVERITY = {
    "critical",
    "warning",
    "info",
    "error",
    "high",
    "medium",
    "low",
    "p0",
    "p1",
    "p2",
    "p3",
    "p4",
}


class FieldError(ValueError):
    """Protocol error. Messages never contain uploaded data."""


def _require(ok, message="评测文件字段或取值无效"):
    if not ok:
        raise FieldError(message)


def _closed(record, fields):
    _require(type(record) is dict and record.keys() == fields, "评测字段缺失或包含未授权字段")


def _enum(value, options):
    _require(type(value) is str and value in options)
    return value


def _unique(items):
    result = dict(items)
    _require(len(items) == len(result), "JSON 字段重复")
    return result


def _finite(value):
    result = float(value)
    _require(math.isfinite(result))
    return result


def strict_loads(raw: bytes | str) -> dict:
    """The input boundary for files and HTTP bodies, before normal JSON parsing."""
    try:
        _require(isinstance(raw, bytes | str) and len(raw) <= MAX_BYTES)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8-sig")
        _require(len(raw.encode()) <= MAX_BYTES)
        result = json.loads(
            raw, object_pairs_hook=_unique, parse_float=_finite, parse_constant=_finite
        )
        _require(type(result) is dict)
        return result
    except FieldError:
        raise
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise FieldError("非有效 UTF-8 JSON 文件") from None


def _digest(data: dict) -> str:
    try:
        encoded = json.dumps(
            data, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
        _require(len(encoded) <= MAX_BYTES)
        return hashlib.sha256(encoded).hexdigest()
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise FieldError("评测数据无效或过大") from None


def _seal(data):
    return {**data, "digest": _digest(data)}


def _verify(data):
    _require(
        data["digest"] == _digest({k: v for k, v in data.items() if k != "digest"}),
        "冻结文件校验失败",
    )


def valid_label(value: Any) -> bool:
    """Only short opaque labels, never arbitrary text or common credential-shaped values."""
    return bool(
        type(value) is str
        and _LABEL.fullmatch(value)
        and value.casefold() not in _UNKNOWN
        and not _UNSAFE.search(value)
    )


def _label(value):
    return value if valid_label(value) else None


def _observations(items):
    _require(type(items) is list and len(items) <= 64)
    result = []
    for item in items:
        _require(type(item) is dict)
        kind = _enum(item.get("kind"), {"metric", "log", "alert"})
        state = _enum(item.get("state"), {"observed", "failed", "missing", "demo"})
        bounds = item.get("range") if kind == "metric" and state == "observed" else None
        if bounds is not None:
            _require(
                type(bounds) is list
                and len(bounds) == 2
                and all(type(v) in (float, int) and -1e100 <= v <= 1e100 for v in bounds)
                and bounds[0] <= bounds[1]
            )
            bounds = list(bounds)
        observation = {
            "kind": kind,
            "state": state,
            "service": _label(item.get("service")),
            "range": bounds,
        }
        metric = item.get("metric")
        if kind == "metric" and metric in (
            "up",
            "request_rate",
            "latency_p95",
            "error_rate",
            "cpu",
            "memory",
        ):
            observation["metric"] = metric
        result.append(observation)
    return result


def _question(row):
    raw = row["severity"]
    severity = raw.casefold() if isinstance(raw, str) else ""
    return {
        "case_id": row["case_id"],
        "service": _label(row["service"]),
        "alert_name": _label(row["alert_name"]),
        "severity": severity if severity in _SEVERITY else "unknown",
        "evidence": _observations(row["evidence"]),
    }


def _answer(row):
    finding = _enum(row["finding"], {"confirmed", "unknown", "false_alarm"})
    service = fault = None
    if finding == "confirmed":
        service, fault = row["actual_service"], row["actual_fault"]
        _require(
            valid_label(service) and valid_label(fault), "已确认根因须使用规范的服务与故障类型标签"
        )
    return {
        "case_id": row["case_id"],
        "finding": finding,
        "actual_service": service,
        "actual_fault": fault,
    }


def _blank(case_id):
    return {
        "case_id": case_id,
        "status": "missing",
        "outcome": "insufficient_evidence",
        "complete": False,
        "predicted_service": None,
        "predicted_fault": None,
        "candidates": [],
        "latency_ms": None,
    }


def _prediction(row, *, historical=False):
    if not historical:
        _closed(row, _PREDICTION)
    _require(type(row["complete"]) is bool)
    if not historical and row["status"] == "missing":
        _require(row == _blank(row["case_id"]), "未提交的样本不能携带诊断结果")
        return row
    status = _enum(row["status"], _TERMINAL)
    outcome = row["outcome"]
    if historical and outcome in ("", None):
        outcome = "legacy_unverified"
    _enum(outcome, _OUTCOMES)
    latency = row["latency_ms"]
    _require(latency is None or (type(latency) is int and 0 <= latency < 2**53))
    choices = row["candidates"]
    _require(type(choices) is list and len(choices) <= 16)
    service, fault = _label(row["predicted_service"]), _label(row["predicted_fault"])
    complete = bool(
        row["complete"] and service and fault and status == "completed" and outcome == "diagnosed"
    )
    if not historical:
        _require(
            service == row["predicted_service"]
            and fault == row["predicted_fault"]
            and all(valid_label(x) for x in choices),
            "候选结果只能用规范标签",
        )
        _require(
            complete == row["complete"] and ((outcome == "diagnosed") == complete),
            "确诊必须已完成并包含服务与机理",
        )
        if outcome == "false_alarm":
            _require(status == "completed" and not (service or fault or choices))
    return {
        "case_id": row["case_id"],
        "status": status,
        "outcome": outcome,
        "predicted_service": service,
        "predicted_fault": fault,
        "complete": complete,
        "candidates": list(dict.fromkeys(x for x in choices if valid_label(x))),
        "latency_ms": latency,
    }


def _index(cases, *, allow_empty=False):
    _require(
        type(cases) is list and int(not allow_empty) <= len(cases) <= MAX_CASES,
        "批次样本数量超出范围",
    )
    index = {}
    for item in cases:
        _require(type(item) is dict)
        key = item.get("case_id")
        _require(type(key) is str and re.fullmatch("[0-9a-f]{32}", key), "匿名样本编号无效")
        _require(key not in index, "样本编号重复")
        index[key] = item
    return index


def _header(environment, batch_id):
    _enum(environment, {"production", "staging"})
    _require(type(batch_id) is str and re.fullmatch("[A-Za-z0-9_-]{1,64}", batch_id))
    return {"batch_id": batch_id, "environment": environment}


def _read_questions(questions):
    _closed(questions, _BASE | {"digest"})
    _require(questions["schema"] == "oncall.field.questions.v1")
    _header(questions["environment"], questions["batch_id"])
    _verify(questions)
    rows = _index(questions["cases"])
    for item in rows.values():
        _closed(item, {"case_id", "service", "alert_name", "severity", "evidence"})
        _require(_question(item) == item)
    return rows


def build_dataset(rows: list[dict], *, environment: str, batch_id: str) -> dict:
    """Use only independently approved records. Input ordering cannot encode review order."""
    header = _header(environment, batch_id)
    indexed = _index(rows)
    ordered = [indexed[key] for key in sorted(indexed)]
    for row in ordered:
        _closed(row, _ROW)
    questions = _seal(
        {
            **header,
            "schema": "oncall.field.questions.v1",
            "cases": [_question(row) for row in ordered],
        }
    )
    private = {**header, "questions_digest": questions["digest"]}
    baseline = _seal(
        {
            **private,
            "schema": "oncall.field.baseline.v1",
            "cases": [_prediction(row, historical=True) for row in ordered],
        }
    )
    answers = _seal(
        {
            **private,
            "schema": "oncall.field.answers.v1",
            "baseline_digest": baseline["digest"],
            "cases": [_answer(row) for row in ordered],
        }
    )
    summary, _ = _score(answers["cases"], _index(baseline["cases"]))
    return {"questions": questions, "answers": answers, "baseline": baseline, "summary": summary}


def template(questions: dict) -> dict:
    cases = _read_questions(questions)
    return {
        "schema": "oncall.field.candidate.v1",
        "batch_id": questions["batch_id"],
        "environment": questions["environment"],
        "questions_digest": questions["digest"],
        "cases": [_blank(key) for key in cases],
    }


def _rate(n, d):
    return {"n": n, "d": d, "rate": n / d if d else None}


def _gate(summary):
    """Thresholds are part of schema v1. An undefined rate never counts as success."""
    reasons = []
    if summary["confirmed"] < MIN_CONFIRMED:
        reasons.append("confirmed_below_30")
    if summary["missing"]:
        reasons.append("missing_predictions")
    if summary["label_coverage"]["rate"] < 0.8:
        reasons.append("label_coverage_below_80pct")
    if summary["failed"] > summary["total"] * 0.1:
        reasons.append("failure_above_10pct")
    for name, minimum in (("service_hit", 0.8), ("fault_hit", 0.7)):
        rate = summary[name]["rate"]
        if rate is None or rate < minimum:
            reasons.append(f"{name}_below_{int(minimum * 100)}pct")
    wrong = summary["wrong_diagnosis"]["rate"]
    if wrong is None or wrong > 0.1:
        reasons.append("wrong_diagnosis_above_10pct_or_undefined")
    state = "insufficient" if summary["confirmed"] < MIN_CONFIRMED else "fail" if reasons else "pass"
    return {"state": state, "reasons": reasons}


def _score(answers, predictions):
    count = Counter()
    scores = {}
    times = []
    for truth in answers:
        key, finding = truth["case_id"], truth["finding"]
        result = predictions.get(key) or _blank(key)
        status, outcome = result["status"], result["outcome"]
        count[finding] += 1
        if result["latency_ms"] is not None:
            times.append(result["latency_ms"])
        issued = result["complete"]
        if status == "missing":
            category = "missing"
        elif status != "completed" or outcome == "dependency_failed":
            category = "failed"
        elif issued:
            category = "diagnosed"
        elif outcome == "false_alarm":
            category = "reported_false_alarm"
        else:
            category = "abstained"
        count[category] += 1

        verdict = category
        if finding == "unknown":
            verdict = "unscorable"
        elif finding == "confirmed":
            service = truth["actual_service"].casefold()
            if status == "completed" and service in {
                value.casefold()
                for value in [result["predicted_service"], *result["candidates"]]
                if value
            }:
                count["candidate_hit"] += 1
            if issued:
                correct = service == result["predicted_service"].casefold()
                exact = (
                    correct
                    and truth["actual_fault"].casefold() == result["predicted_fault"].casefold()
                )
                count["service_hit"] += correct
                count["fault_hit"] += exact
                verdict = "exact" if exact else "wrong_fault" if correct else "wrong_service"
            elif category == "reported_false_alarm":
                verdict = "missed_incident"
        elif category == "reported_false_alarm":
            count["false_alarm_hit"] += 1
            verdict = "false_alarm_hit"
        elif issued:
            verdict = "overdiagnosed_alarm"
        if finding != "unknown" and issued:
            count["scorable_issued"] += 1
            count["wrong"] += verdict != "exact"
        scores[key] = verdict

    times.sort()
    total = len(answers)
    submitted = total - count["missing"]
    summary = {
        "total": total,
        "submitted": submitted,
        **{
            key: count[key]
            for key in (
                "missing",
                "confirmed",
                "false_alarm",
                "unknown",
                "diagnosed",
                "failed",
                "abstained",
                "reported_false_alarm",
            )
        },
        "coverage": _rate(submitted, total),
        "label_coverage": _rate(total - count["unknown"], total),
        **{
            key: _rate(count[key], count["confirmed"])
            for key in ("service_hit", "fault_hit", "candidate_hit")
        },
        "wrong_diagnosis": _rate(count["wrong"], count["scorable_issued"]),
        "false_alarm_hit": _rate(count["false_alarm_hit"], count["false_alarm"]),
        "latency_ms": {
            "n": len(times),
            **{
                f"p{k}": times[(len(times) * k + 99) // 100 - 1] if times else None
                for k in (50, 95, 99)
            },
        },
    }
    summary["gate"] = _gate(summary)
    return summary, scores


def compare(questions: dict, answers: dict, baseline: dict, candidate: dict) -> dict:
    """Pair by exact case ID; omission never shortens the evaluation cohort."""
    questions_by_id = _read_questions(questions)
    common = _BASE | {"questions_digest"}
    _closed(answers, common | {"digest", "baseline_digest"})
    _closed(baseline, common | {"digest"})
    _closed(candidate, common)
    _verify(answers)
    _verify(baseline)
    _require(answers["baseline_digest"] == baseline["digest"], "基线文件与冻结批次不匹配")
    for kind, data in (("answers", answers), ("baseline", baseline), ("candidate", candidate)):
        _require(data["schema"] == f"oncall.field.{kind}.v1")
        _require(
            data["questions_digest"] == questions["digest"]
            and data["environment"] == questions["environment"]
            and data["batch_id"] == questions["batch_id"],
            "文件来自不同批次或环境",
        )
    labels = _index(answers["cases"])
    frozen = _index(baseline["cases"])
    submitted = _index(candidate["cases"], allow_empty=True)
    _require(labels.keys() == frozen.keys() == questions_by_id.keys(), "冻结样本不完整")
    _require(submitted.keys() <= labels.keys(), "候选包含批次外的样本")
    for row in labels.values():
        _closed(row, _ANSWER)
        _require(row == _answer(row))
    for row in frozen.values():
        _closed(row, _PREDICTION)
        _require(row == _prediction(row, historical=True))
    results = {key: _prediction(row) for key, row in submitted.items()}
    before, original = _score(answers["cases"], frozen)
    after, proposed = _score(answers["cases"], results)
    paired = {"improved": 0, "regressed": 0, "unchanged": 0}
    details = []
    for key in sorted(labels):
        old, new = original[key], proposed[key]
        if old == "unscorable":
            change = "unscorable"
        else:
            hits = {"exact", "false_alarm_hit"}
            delta = int(new in hits) - int(old in hits)
            change = {-1: "regressed", 0: "unchanged", 1: "improved"}[delta]
            paired[change] += 1
        details.append({"case_id": key, "baseline": old, "candidate": new, "change": change})
    return {
        "batch_id": questions["batch_id"],
        "environment": questions["environment"],
        "questions_digest": questions["digest"],
        "answers_digest": answers["digest"],
        "candidate_digest": _digest(candidate),
        "baseline": before,
        "candidate": after,
        "paired": paired,
        "cases": details,
    }
