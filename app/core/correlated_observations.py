"""Read-only hints from scoped observations. Never a source of diagnosis authority."""

import json
import math
import re
from collections import Counter
from datetime import datetime

from app.core.evidence import evidence_response_layers, is_demo_source, valid_evidence
from app.core.log_signals import LEVELS
from app.core.production_evidence import evidence_metadata

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_TIMEOUT = re.compile(r"timeout|timed\s+out|deadline exceeded|超时", re.I)
_COUNTER = re.compile(r"\b(busy|active|limit|capacity)\s*[=:]\s*(\d{1,10})\b(?!\.)", re.I)
_UNITS = {
    "error_rate": "ratio",
    "latency_p95": "seconds",
    "up": "boolean",
    "request_rate": "requests/second",
    "cpu": "percent_of_one_cpu_core",
    "memory": "bytes",
}


def _instant(value):
    if type(value) in (int, float) and math.isfinite(value):
        return value / 1000 if value >= 1e12 else value
    stamp = datetime.fromisoformat(value)
    if not stamp.tzinfo:
        raise ValueError("Ambiguous timestamp")
    return stamp.timestamp()


def _bad(layer):
    return (
        layer.get("success", True) is not True
        or layer.get("data_status", "available") != "available"
        or any(
            layer.get(k) for k in ("error", "Error", "isError", "truncated", "possibly_truncated")
        )
    )


def _expected_window(start, end, query):
    minutes = query.get("lookback_minutes", 15)
    return (
        type(minutes) is int
        and 1 <= minutes <= 1440
        and start > 0
        and abs((end - start) - 60 * minutes) < 1
    )


def _logs(data, name, demo, query):
    start, end = (data["query"][field] / 1000 for field in ("From", "To"))
    records = data["records"]
    if (
        not _expected_window(start, end, query)
        or data["source"] != ("demo.cls.search_log" if demo else "cls.SearchLog")
        or not isinstance(records, list)
        or not 0 < len(records) <= 100
        or len(records) != data.get("returned_count", len(records))
    ):
        return {}
    result = {}
    for record in records:
        raw = record.get("LogJson", record)
        if isinstance(raw, str):
            raw = json.loads(raw)
        if (
            _bad(record)
            or _bad(raw)
            or raw["service"] != name
            or raw["level"] not in LEVELS
            or not isinstance(raw["message"], str)
            or not raw["message"].strip()
            or (not demo and raw.get("provenance") == "synthetic_fixture")
        ):
            return {}
        trace = raw.get("trace_id")
        if (
            not isinstance(trace, str)
            or not _ID.fullmatch(trace)
            or trace.lower() in ("none", "null", "unknown", "nan", "undefined")
            or not trace.strip("0")
        ):
            continue
        when = _instant(raw.get("timestamp", record.get("Time")))
        if not start <= when <= end:
            return {}
        text = raw["message"][:2048]
        counts = {k.lower(): int(v) for k, v in _COUNTER.findall(text)}
        full = any(
            counts.get(k, 0) >= counts.get(limit, 0) > 0
            for k, limit in (("busy", "capacity"), ("active", "limit"))
        )
        # Repeated trace IDs on a single side are ambiguous without span IDs.
        result[trace] = None if trace in result else (when, bool(_TIMEOUT.search(text)), full)
    return {trace: event for trace, event in result.items() if event}


def _reading(data, query):
    key, value = data["metric"], data["latest"]
    if (
        data["source"] != "prometheus"
        or data["data_status"] != "available"
        or key != query["metric"]
        or key not in _UNITS
        or data["unit"] != _UNITS[key]
        or type(value) not in (int, float)
        or not math.isfinite(value)
        or value < 0
        or (key == "error_rate" and value > 1)
        or (key == "up" and value not in (0, 1))
    ):
        return None
    points = data["data_points"]
    if not points or any(_bad(point) for point in points) or points[-1]["value"] != value:
        return None
    window = data["time_range"]
    start, end = (_instant(window[k]) for k in ("start", "end"))
    if (
        not _expected_window(start, end, query)
        or not start <= _instant(points[-1]["timestamp"]) <= end
    ):
        return None
    return key, value, start, end


def correlate_observations(evidence, scope, catalog):
    """Join direct calls only. Expose counts and source refs, never trace IDs or log text."""
    if (
        not isinstance(scope, str)
        or not scope.strip()
        or not isinstance(evidence, list)
        or len(evidence) > 64
        or not isinstance(catalog, dict)
    ):
        return {}
    refs = Counter(
        r["evidence_ref"]
        for r in evidence
        if isinstance(r, dict) and isinstance(r.get("evidence_ref"), str)
    )
    logs, metrics, populations = {}, {}, set()
    for row in evidence:
        try:
            if row["task_scope"] != scope or row["success"] is not True:
                continue
            ref, kind, query = row["evidence_ref"], row["evidence_type"], row["query"]
            name = query["service_name"]
            if (
                not _ID.fullmatch(ref)
                or refs[ref] != 1
                or not _ID.fullmatch(name)
                or name not in catalog
                or row["source"]
                != {"log": "query_service_logs", "metric": "query_service_metric"}[kind]
            ):
                continue
            layers = evidence_response_layers(row)
            if not layers or any(_bad(layer) for layer in layers):
                continue
            data = layers[-1]
            if data["service_name"] != name or data["success"] is not True:
                continue
            meta = evidence_metadata(row)
            demo = is_demo_source(data)
            if meta.services != {name} or (
                not demo
                and ("synthetic_fixture" in meta.markers or meta.invalid or not valid_evidence(row))
            ):
                continue
            populations.add(demo)
            if kind == "log":
                events = _logs(data, name, demo, query)
                if events:
                    logs[name] = None if name in logs else (ref, events)
            elif reading := _reading(data, query):
                metric, *sample = reading
                key = name, metric
                metrics[key] = None if key in metrics else (ref, *sample)
        except (
            AttributeError,
            KeyError,
            TypeError,
            ValueError,
            IndexError,
            OverflowError,
            OSError,
            RecursionError,
        ):
            continue
    if len(populations) != 1:
        return {}
    edges = []
    for caller, left in sorted(logs.items()):
        entry = catalog[caller]
        deps = entry.get("depends_on") if isinstance(entry, dict) else None
        if not left or not isinstance(deps, (list, tuple)):
            continue
        for dep, right in sorted(logs.items()):
            if not right or caller == dep or dep not in deps:
                continue
            pairs = [
                (a, b)
                for trace, a in left[1].items()
                if (b := right[1].get(trace)) and abs(a[0] - b[0]) <= 5
            ]
            if not pairs:
                continue
            edge = {
                "caller": caller,
                "dependency": dep,
                "log_refs": [left[0], right[0]],
                "shared_traces": len(pairs),
                "caller_timeout": sum(a[1] for a, b in pairs),
                "dependency_at_capacity": sum(b[2] for a, b in pairs),
                "caller_at_capacity": sum(a[2] for a, b in pairs),
                "dependency_logged_later": sum(b[0] > a[0] for a, b in pairs),
                "metrics": [],
            }
            for (service, key), value in sorted(metrics.items()):
                if value and service in (caller, dep):
                    ref, latest, start, end = value
                    if all(start <= event[0] <= end for pair in pairs for event in pair):
                        edge["metrics"].append(
                            {
                                "service": service,
                                "metric": key,
                                "latest": latest,
                                "unit": _UNITS[key],
                                "ref": ref,
                            }
                        )
            edges.append(edge)
            if len(edges) == 3:
                break
        if len(edges) == 3:
            break
    if not edges:
        return {}
    packet = {
        "is_demo": populations.pop(),
        "edges": edges,
        "limitations": "仅列最多三组目录直接依赖，同一调用链的错误记录相差不超过五秒。容量线索来自日志计数，指标为窗口末值。调用方自身饱和或依赖晚报需检查其他解释。时序和超时均不能证明因果，演练不可确诊。",
    }
    # Drop entire readings instead of cutting JSON or losing attribution fields.
    while len(json.dumps(packet).encode()) > 4096:
        largest = max(edges, key=lambda e: len(e["metrics"]))
        if not largest["metrics"]:
            return {}
        largest["metrics"].pop()
        packet["metrics_omitted"] = True
    return packet
