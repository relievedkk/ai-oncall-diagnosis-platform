"""Offline public postmortems. Nothing here can create a production field batch."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from datetime import date
from hashlib import sha256
from pathlib import Path

from app.evaluation.field import FieldError, strict_loads

CATALOG = Path(__file__).with_name("public_incidents_v1.json")
CATALOG_DIGEST = "fe6a788c31b6db29b7ec69926de20e225cf0a271904fa637f583feb2660924f3"
MODEL_RUN = CATALOG.with_name("public_run_v1.json")
RUN_DIGEST = "02c64728efeb5ed77de300f21d50b3b850252363d838aea9a05941b82bcd78a2"
MAX_SUBMISSION = 256 * 1024
COMPONENTS = {
    "database": "数据库",
    "cache": "缓存",
    "queue": "队列",
    "network": "网络与路由",
    "identity": "身份与授权",
    "compute": "计算与任务资源",
    "storage": "存储",
    "application": "应用服务",
}
MECHANISMS = {
    "configuration": "配置错误",
    "query": "查询或事务开销",
    "saturation": "资源耗尽或限流",
    "hardware": "硬件、存储 I/O 或供电",
    "credential": "凭据失效或不同步",
    "dependency": "外部依赖中断或退化",
    "maintenance": "维护或迁移操作",
    "software": "软件缺陷或不兼容",
}
CALIBRATION_VERSION = "public-retrieval-loo-beta-v1"
ABSTAIN_CONFIDENCE_THRESHOLD = 0.25
OBSERVED = ("surfaces", "signals", "symptom")
PREDICTION = {"id", "status", "component", "mechanism"}


def digest(value):
    data = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return sha256(data.encode("utf8")).hexdigest()


def catalog():
    # Never let a user-selected file change the list of targets or the answer key.
    try:
        raw = strict_loads(CATALOG.read_bytes())
        if digest(raw) != CATALOG_DIGEST:
            raise FieldError("公开复盘库版本不匹配")
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise FieldError("无法校验公开复盘库") from None
    history, targets = [], []
    dates = set()
    cutoff = date.fromisoformat(raw["cutoff"])
    for row in raw["cases"]:
        event = date.fromisoformat(row["date"])
        source = raw["reports"][row["report"]]
        published = date.fromisoformat(source["published"])
        if (
            event in dates
            or published < event
            or not row["cause"]
            or row["component"] not in COMPONENTS
            or row["mechanism"] not in MECHANISMS
            or not re.fullmatch(
                r"https://blog\.github\.com/news-insights/company-news/github-availability-report-[a-z]+-20[2-9][0-9]/",
                source["url"],
            )
        ):
            raise FieldError("事故归属、标签或出处不符合协议")
        dates.add(event)
        # Opaque IDs make ordering independent of publication dates. They do not provide secrecy.
        case_id = digest([raw["publisher"], row["date"], "public-v1"])[:24]
        entry = {**row, **source, "id": case_id}
        if published < cutoff:
            history.append(entry)
        elif event >= cutoff:
            targets.append(entry)
        else:
            raise FieldError("参考资料发布时间与评测窗口重叠")
    if not history or len(targets) < 30 or len({r["id"] for r in history + targets}) != len(dates):
        raise FieldError("公开事故数量不足或编号重复")
    return raw, history, sorted(targets, key=lambda r: r["id"])


def visible(row):
    return {key: row[key] for key in ("id", *OBSERVED)}


def questions(targets):
    data = {
        "schema": "oncall.public.questions.v1",
        "scope": "public",
        "components": COMPONENTS,
        "mechanisms": MECHANISMS,
        "cases": [visible(r) for r in targets],
    }
    return {**data, "digest": digest(data)}


def template(q):
    return {
        "schema": "oncall.public.predictions.v1",
        "questions_digest": q["digest"],
        "cases": [
            {"id": r["id"], "status": "missing", "component": None, "mechanism": None}
            for r in q["cases"]
        ],
    }


def _check(candidate, q):
    if (
        type(candidate) is not dict
        or set(candidate) != {"schema", "questions_digest", "cases"}
        or candidate["schema"] != "oncall.public.predictions.v1"
        or candidate["questions_digest"] != q["digest"]
        or type(candidate["cases"]) is not list
        or len(candidate["cases"]) > len(q["cases"])
    ):
        raise FieldError("需使用与本版公开事故题目匹配的预测模板")
    allowed = {r["id"] for r in q["cases"]}
    result = {}
    for row in candidate["cases"]:
        if (
            type(row) is not dict
            or set(row) != PREDICTION
            or type(row["id"]) is not str
            or row["id"] not in allowed
            or row["id"] in result
        ):
            raise FieldError("预测编号不匹配或重复")
        if row["status"] == "diagnosed":
            if not (
                isinstance(row["component"], str)
                and row["component"] in COMPONENTS
                and isinstance(row["mechanism"], str)
                and row["mechanism"] in MECHANISMS
            ):
                raise FieldError("判定时需同时提供有效的组件与机理")
        elif (
            row["status"] not in ("missing", "abstained", "failed")
            or row["component"] is not None
            or row["mechanism"] is not None
        ):
            raise FieldError("未确诊的样本不得提交标签")
        result[row["id"]] = row
    return result


def _bigrams(value):
    text = re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", value.lower())
    return {text[i : i + 2] for i in range(len(text) - 1)}


def _overlap(a, b):
    return len(a & b) / len(a | b) if a or b else 0.0


def _similarity(a, b):
    return (
        0.5 * _overlap(set(a["surfaces"]), set(b["surfaces"]))
        + 0.3 * _overlap(set(a["signals"]), set(b["signals"]))
        + 0.2 * _overlap(_bigrams(a["symptom"]), _bigrams(b["symptom"]))
    )


def _frequent(records):
    return Counter((r["component"], r["mechanism"]) for r in records).most_common(1)[0][0]


def _raw_confidence(neighbors, votes):
    if not neighbors or not votes:
        return 0.0
    top = neighbors[0][0]
    second = neighbors[1][0] if len(neighbors) > 1 else 0.0
    agreement = votes.most_common(1)[0][1] / max(0.0001, sum(votes.values()))
    return 0.55 * top + 0.25 * (top - second) + 0.20 * agreement


def _calibration_bins(history):
    """Build a leave-one-out reliability table from historical labels only."""
    samples = []
    for index, row in enumerate(history):
        reference = history[:index] + history[index + 1 :]
        neighbors = sorted(
            ((_similarity(row, item), item) for item in reference),
            key=lambda pair: (-pair[0], pair[1]["id"]),
        )[:3]
        votes = Counter((item["component"], item["mechanism"]) for score, item in neighbors if score > 0)
        if not votes:
            samples.append((0.0, False))
            continue
        predicted = votes.most_common(1)[0][0]
        samples.append((
            _raw_confidence(neighbors, votes),
            predicted == (row["component"], row["mechanism"]),
        ))
    samples.sort(key=lambda item: item[0])
    return [samples[index * len(samples) // 4 : (index + 1) * len(samples) // 4] for index in range(4)]


def _calibrated_confidence(raw_score, bins):
    for bucket in bins:
        if bucket and raw_score <= bucket[-1][0]:
            return round((sum(int(correct) for _, correct in bucket) + 1) / (len(bucket) + 2), 4)
    bucket = bins[-1] if bins else []
    return round((sum(int(correct) for _, correct in bucket) + 1) / (len(bucket) + 2), 4) if bucket else 0.0


def predict(history, q):
    """Only historical labels and observable questions cross the prediction boundary."""
    candidate = template(q)
    links = {}
    bins = _calibration_bins(history)
    for question, out in zip(q["cases"], candidate["cases"], strict=True):
        neighbors = sorted(
            ((_similarity(question, h), h) for h in history), key=lambda p: (-p[0], p[1]["id"])
        )[:3]
        votes = Counter()
        for score, row in neighbors:
            if score > 0:
                votes[(row["component"], row["mechanism"])] += score
        links[question["id"]] = [
            {"id": r["id"], "score": round(score, 4)} for score, r in neighbors if score > 0
        ]
        if not votes:
            out["status"] = "abstained"
            links[question["id"]] = {
                "references": links[question["id"]],
                "confidence": 0.0,
                "calibration": CALIBRATION_VERSION,
                "abstention_reason": "没有可用的历史相似证据",
            }
            continue
        raw_score = _raw_confidence(neighbors, votes)
        confidence = _calibrated_confidence(raw_score, bins)
        links[question["id"]] = {
            "references": links[question["id"]],
            "confidence": confidence,
            "raw_score": round(raw_score, 4),
            "calibration": CALIBRATION_VERSION,
        }
        if confidence < ABSTAIN_CONFIDENCE_THRESHOLD:
            out["status"] = "abstained"
            links[question["id"]]["abstention_reason"] = (
                f"历史留一法校准置信度 {confidence:.2f} 低于弃答阈值 "
                f"{ABSTAIN_CONFIDENCE_THRESHOLD:.2f}"
            )
            continue
        component, mechanism = votes.most_common(1)[0][0]
        out.update(status="diagnosed", component=component, mechanism=mechanism)
    return candidate, links


def _rate(n, d):
    if not d:
        return {"n": n, "d": d, "rate": None, "wilson95": None}
    z = 1.959963984540054
    p = n / d
    denom = 1 + z * z / d
    mid = (p + z * z / (2 * d)) / denom
    half = z * math.sqrt((p * (1 - p) + z * z / (4 * d)) / d) / denom
    return {"n": n, "d": d, "rate": n / d, "wilson95": [max(0, mid - half), min(1, mid + half)]}


def _score(rows):
    total = len(rows)
    issued = sum(r["status"] == "diagnosed" for r in rows)
    exact = sum(r["exact"] for r in rows)
    return {
        "total": total,
        "diagnosed": issued,
        **{
            state: sum(r["status"] == state for r in rows)
            for state in ("missing", "abstained", "failed")
        },
        "coverage": _rate(issued, total),
        "abstention_rate": _rate(total - issued, total),
        "precision_at_coverage": _rate(exact, issued),
        "component_hit": _rate(sum(r["component_hit"] for r in rows), total),
        "mechanism_hit": _rate(sum(r["mechanism_hit"] for r in rows), total),
        "exact": _rate(exact, total),
        "wrong_diagnosis": _rate(issued - exact, issued),
    }


def evaluate(candidate=None):
    raw, history, targets = catalog()
    q = questions(targets)
    retrieval, links = predict(history, q)
    historical = {row["id"]: row for row in retrieval["cases"]}
    computed = candidate is None
    if computed:
        candidate = retrieval
    answers = _check(candidate, q)
    majority = _frequent(history)
    rows = []
    for truth in sorted(targets, key=lambda r: r["date"]):
        ident = truth["id"]
        pred = answers.get(ident, {"status": "missing", "component": None, "mechanism": None})
        previous = historical[ident]
        component = truth["component"] == pred["component"]
        mechanism = truth["mechanism"] == pred["mechanism"]
        rows.append(
            {
                **truth,
                "status": pred["status"],
                "predicted_component": pred["component"],
                "predicted_mechanism": pred["mechanism"],
                "component_hit": component,
                "mechanism_hit": mechanism,
                "exact": component and mechanism,
                "baseline_exact": majority == (truth["component"], truth["mechanism"]),
                "retrieval_component": previous["component"],
                "retrieval_mechanism": previous["mechanism"],
                "retrieval_exact": all(previous[k] == truth[k] for k in ("component", "mechanism")),
        "references": links[ident].get("references", []) if computed else [],
        "confidence": links[ident].get("confidence") if computed else None,
        "abstention_reason": links[ident].get("abstention_reason", "") if computed else "",
            }
        )
    before = sum(r["baseline_exact"] for r in rows)
    return {
        "schema": "oncall.public.result.v1",
        "scope": "public",
        "production_eligible": False,
        "publisher": raw["publisher"],
        "cutoff": raw["cutoff"],
        "catalog_digest": CATALOG_DIGEST,
        "questions_digest": q["digest"],
        "predictions_digest": digest(candidate),
        "method": "similarity_top3_v1" if computed else "imported",
        "reference_count": len(history),
        "source_count": len({r["url"] for r in rows}),
        "baseline": {
            "component": majority[0],
            "mechanism": majority[1],
            "exact": _rate(before, len(rows)),
        },
        "improved": sum(not r["baseline_exact"] and r["exact"] for r in rows),
        "regressed": sum(r["baseline_exact"] and not r["exact"] for r in rows),
        "vs_retrieval": {
            "exact": _rate(sum(r["retrieval_exact"] for r in rows), len(rows)),
            "improved": sum(not r["retrieval_exact"] and r["exact"] for r in rows),
            "regressed": sum(r["retrieval_exact"] and not r["exact"] for r in rows),
        },
        "summary": _score(rows),
        "calibration": {
            "version": CALIBRATION_VERSION,
            "threshold": ABSTAIN_CONFIDENCE_THRESHOLD,
            "reference_count": len(history),
            "method": "leave_one_out_beta_smoothed_reliability_bins",
        },
        "by_component": {
            key: _score([r for r in rows if r["component"] == key])
            for key in sorted({r["component"] for r in rows})
        },
        "components": COMPONENTS,
        "mechanisms": MECHANISMS,
        "cases": rows,
    }


def model_report():
    """Re-score the recorded isolated CPU run. No model request during normal page views."""
    try:
        package = strict_loads(MODEL_RUN.read_bytes())
        if digest(package) != RUN_DIGEST:
            raise FieldError("本地模型复验记录不匹配")
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise FieldError("无法核对本地模型复验记录") from None
    report = evaluate(package["predictions"])
    meta = package["execution"]
    stats = report["summary"]
    timings = {item["id"]: item for item in meta["requests"]}
    if (
        meta["questions_digest"] != report["questions_digest"]
        or meta["predictions_digest"] != report["predictions_digest"]
        or len(timings) != len(meta["requests"])
        or any(meta[k] != stats[k] for k in ("total", "missing", "failed"))
        or any(
            timings.get(row["id"], {}).get("status", "missing") != row["status"]
            for row in report["cases"]
        )
    ):
        raise FieldError("模型记录与评测范围不一致")
    report.update(
        method=meta["method"],
        run_digest=RUN_DIGEST,
        execution={
            **{k: v for k, v in package.items() if k not in {"predictions", "execution"}},
            **{k: v for k, v in meta.items() if k != "requests"},
        },
    )
    for row in report["cases"]:
        row["elapsed_ms"] = timings.get(row["id"], {}).get("elapsed_ms")
    return report


def artifact(part):
    if part == "model":
        return model_report()
    _, history, targets = catalog()
    q = questions(targets)
    if part == "questions":
        return q
    if part == "template":
        return template(q)
    if part == "reference":
        return {"schema": "oncall.public.reference.v1", "cases": history}
    if part == "predictions":
        return predict(history, q)[0]
    if part == "report":
        return evaluate()
    raise FieldError("未知文件类型")


def main(argv=None):
    parser = argparse.ArgumentParser(description="公开真实故障复验。结果不计入生产池。")
    parser.add_argument(
        "part", choices=("questions", "template", "reference", "predictions", "report", "model")
    )
    parser.add_argument("--candidate", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.candidate:
            if args.part != "report":
                raise FieldError("只有 report 接受预测文件")
            with args.candidate.open("rb") as f:
                data = f.read(MAX_SUBMISSION + 1)
            if len(data) > MAX_SUBMISSION:
                raise FieldError("预测文件超过 256 KiB")
            result = evaluate(strict_loads(data))
        else:
            result = artifact(args.part)
        with args.out.open("x", encoding="utf8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.write("\n")
        if args.part in ("report", "model"):
            s = result["summary"]
            print(
                f"公开事故 {s['total']} 例，联合命中 {s['exact']['n']}，漏交 {s['missing']}，不计入生产评测"
            )
            if s["missing"] or s["failed"]:
                return 3
        return 0
    except (OSError, FieldError):
        print("公开复验失败，请检查原始数据、输入格式或输出文件是否已存在", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
