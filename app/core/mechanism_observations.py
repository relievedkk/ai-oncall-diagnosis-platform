"""Bounded, read-only mechanism clues from manual production observations.

This module deliberately reports observations rather than diagnoses.  Every item
is tied to one evidence reference and contains no log text, identifiers, or
instructions.  It accepts the same query-service envelopes used by manual scan.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from datetime import datetime
from statistics import median
from typing import Any

from app.core.evidence import evidence_response_layers, is_demo_source
from app.core.log_signals import LEVELS
from app.core.production_evidence import evidence_metadata

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_CODES = {
    "EMFILE": "process_file_descriptor_exhaustion",
    "ENFILE": "host_file_descriptor_exhaustion",
    "ENOSPC": "no_space_left_on_device",
    "EIO": "io_error",
}
_CODE_RE = re.compile(r"\b(?:EMFILE|ENFILE|ENOSPC|EIO)\b", re.I)
_OOM_RE = re.compile(
    r"\b(?:out\s+of\s+memory|oom[-_ ]kill|oom_kill|killed\s+process)\b", re.I
)
_WAIT_RE = re.compile(
    r"(?:connection|db|database|pool|session).{0,80}"
    r"(?:checkout|acqui(?:re|sition)|wait|pending).{0,80}"
    r"(?:timeout|timed\s+out|deadline\s+exceeded|超时)",
    re.I,
)
_NUM_RE = re.compile(r"\b([a-z][a-z0-9_.-]{1,31})\s*[=:]\s*(\d{1,12})\b", re.I)
_PACKET_RE = re.compile(
    r"\b(lost[_ -]?packets?|packet[_ -]?loss|retrans(?:mits?|missions?)|"
    r"retransmit[_ -]?count)\s*[=:]\s*(\d{1,12})\b",
    re.I,
)
_UNITS = {"latency_p95": "seconds"}
_COUNT_KEYS = frozenset(
    {
        "lost_packets",
        "packet_loss",
        "packet_loss_count",
        "retransmits",
        "retransmissions",
        "retransmit_count",
        "busy",
        "active",
        "capacity",
        "limit",
        "pending",
        "wait_ms",
        "wait_milliseconds",
    }
)
_WAIT_KEYS = frozenset({"busy", "active", "capacity", "limit", "pending", "wait_ms", "wait_milliseconds"})


def _instant(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("boolean timestamp")
    if isinstance(value, (int, float)) and math.isfinite(value):
        return value / 1000 if value >= 1e12 else value
    if isinstance(value, str):
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not stamp.tzinfo:
            raise ValueError("ambiguous timestamp")
        return stamp.timestamp()
    raise ValueError("invalid timestamp")


def _expected_window(start: float, end: float, query: dict[str, Any]) -> bool:
    minutes = query.get("lookback_minutes", 15)
    return (
        type(minutes) is int
        and 1 <= minutes <= 1440
        and start > 0
        and end > start
        and abs((end - start) - 60 * minutes) < 1
    )


def _failed(layer: dict[str, Any]) -> bool:
    return (
        layer.get("success", True) is not True
        or layer.get("data_status", "available") != "available"
        or any(layer.get(key) for key in ("error", "Error", "isError", "truncated", "possibly_truncated"))
    )


def _number(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0 or int(value) != value or value > 10**12:
        return None
    return int(value)


def _counts(raw: dict[str, Any], message: str) -> dict[str, int]:
    found: dict[str, int] = {}

    def collect(value: Any, depth: int = 0) -> None:
        if depth > 3:
            return
        if isinstance(value, dict):
            for key, child in value.items():
                name = str(key).casefold().replace("-", "_")
                if name in _COUNT_KEYS:
                    number = _number(child)
                    if number is not None:
                        found[name] = number
                if isinstance(child, (dict, list)):
                    collect(child, depth + 1)
        elif isinstance(value, list):
            for child in value[:16]:
                collect(child, depth + 1)

    collect(raw)
    for key, value in _NUM_RE.findall(message):
        name = key.casefold().replace("-", "_")
        if name in _COUNT_KEYS and name not in found:
            found[name] = int(value)
    for key, value in _PACKET_RE.findall(message):
        name = key.casefold().replace("-", "_")
        if name.startswith("lost") or name.startswith("packet"):
            name = "lost_packets"
        elif name.startswith("retrans"):
            name = "retransmits"
        found[name] = int(value)
    return found


def _structured_codes(raw: Any, depth: int = 0) -> list[str]:
    if depth > 3:
        return []
    found: list[str] = []
    if isinstance(raw, dict):
        for key, value in raw.items():
            if str(key).casefold() in {"errno", "error_code", "code"} and isinstance(value, str):
                found.extend(_CODE_RE.findall(value))
            elif isinstance(value, (dict, list)):
                found.extend(_structured_codes(value, depth + 1))
    elif isinstance(raw, list):
        for child in raw[:16]:
            found.extend(_structured_codes(child, depth + 1))
    return found


def _has_oom_flag(raw: Any, depth: int = 0) -> bool:
    if depth > 3:
        return False
    if isinstance(raw, dict):
        if raw.get("oom_kill") is True:
            return True
        return any(_has_oom_flag(value, depth + 1) for value in raw.values() if isinstance(value, (dict, list)))
    if isinstance(raw, list):
        return any(_has_oom_flag(value, depth + 1) for value in raw[:16])
    return False


def _has_oom_marker(raw: Any, depth: int = 0) -> bool:
    if depth > 3:
        return False
    if isinstance(raw, dict):
        for key, value in raw.items():
            if str(key).casefold() in {"event", "event_type", "reason", "type"} and isinstance(value, str):
                marker = value.casefold().replace("-", "_")
                if marker in {"kernel_oom", "out_of_memory", "oom_kill", "kernel_oom_kill"}:
                    return True
            if isinstance(value, (dict, list)) and _has_oom_marker(value, depth + 1):
                return True
    elif isinstance(raw, list):
        return any(_has_oom_marker(value, depth + 1) for value in raw[:16])
    return False


def _log_signals(data: dict[str, Any], name: str, ref: str, demo: bool, query: dict[str, Any]) -> list[dict[str, Any]]:
    if data.get("source") != ("demo.cls.search_log" if demo else "cls.SearchLog"):
        return []
    window = data.get("query")
    records = data.get("records")
    if not isinstance(window, dict) or not isinstance(records, list) or not 0 < len(records) <= 100:
        return []
    if data.get("returned_count", len(records)) != len(records):
        return []
    try:
        start, end = (_instant(window[key]) for key in ("From", "To"))
    except (KeyError, TypeError, ValueError, OverflowError):
        return []
    if not _expected_window(start, end, query):
        return []
    codes: dict[str, int] = Counter()
    waits: dict[str, int] = Counter()
    packets: dict[str, int] = Counter()
    packet_seen = False
    oom = 0
    for record in records:
        if not isinstance(record, dict) or _failed(record):
            return []
        raw = record.get("LogJson", record)
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError, RecursionError):
                return []
        if not isinstance(raw, dict) or _failed(raw):
            return []
        if raw.get("service") != name or raw.get("level") not in LEVELS:
            return []
        message = raw.get("message")
        if not isinstance(message, str) or not message.strip():
            return []
        try:
            when = _instant(raw.get("timestamp", record.get("Time")))
        except (TypeError, ValueError, OverflowError):
            return []
        if not start <= when <= end:
            return []
        text = message[:2048]
        # The structured code and exact code token are both direct observations.
        code_values = []
        code_values.extend(_structured_codes(raw))
        code_values.extend(_CODE_RE.findall(text))
        for code in code_values:
            codes[code.upper()] += 1
        if _OOM_RE.search(text) or _has_oom_flag(raw) or _has_oom_marker(raw):
            oom += 1
        counts = _counts(raw, text)
        if _WAIT_RE.search(text) and (
            counts.get("busy", -1) >= counts.get("capacity", 0) > 0
            or counts.get("active", -1) >= counts.get("limit", 0) > 0
            or counts.get("pending", 0) > 0
        ):
            for key in _WAIT_KEYS:
                if key in counts:
                    waits[key] += counts[key]
        for key in ("lost_packets", "packet_loss", "packet_loss_count", "retransmits", "retransmissions", "retransmit_count"):
            if key in counts:
                packet_seen = True
                packets["lost_packets" if key.startswith(("lost", "packet")) else "retransmits"] += counts[key]
    signals: list[dict[str, Any]] = []
    for code, count in sorted(codes.items()):
        signals.append(
            {
                "service": name,
                "ref": ref,
                "kind": "direct_error_code",
                "code": code,
                "observation": f"结构化错误码 {code} 出现 {count} 次",
                "warning": "这是直接观测线索，不能单独确诊根因。",
            }
        )
    if oom:
        signals.append(
            {
                "service": name,
                "ref": ref,
                "kind": "kernel_oom_signal",
                "observation": f"日志含内核 OOM 终止模式 {oom} 次",
                "warning": "只表示内核终止模式，仍需核对节点级内存和竞争原因。",
            }
        )
    if waits:
        detail = {key: value for key, value in sorted(waits.items()) if value}
        signals.append(
            {
                "service": name,
                "ref": ref,
                "kind": "connection_wait",
                "counters": detail,
                "observation": "连接池等待超时且日志计数显示容量或排队压力",
                "warning": "只能说明获取连接时等待，不能推断连接泄漏或下游根因。",
            }
        )
    if packet_seen:
        positive = any(packets.values())
        signals.append(
            {
                "service": name,
                "ref": ref,
                "kind": "packet_retransmission",
                "counters": dict(sorted(packets.items())),
                "observation": "日志包含明确的丢包或重传计数"
                if positive
                else "日志中的丢包和重传计数均为零",
                "counter_evidence": ("存在正计数，需结合接口和时延反证。" if positive else "零计数只反驳该窗口内的已观测丢包或重传。"),
                "warning": "计数不能单独确认网络根因。",
            }
        )
    return signals


def _latency_recovery(data: dict[str, Any], name: str, ref: str, query: dict[str, Any]) -> dict[str, Any] | None:
    if (
        data.get("source") != "prometheus"
        or data.get("metric") != "latency_p95"
        or query.get("metric") != "latency_p95"
        or data.get("unit") != _UNITS["latency_p95"]
        or data.get("data_status") != "available"
        or data.get("missing_slots", 0) or data.get("partial_slots", 0)
    ):
        return None
    points = data.get("data_points")
    window = data.get("time_range")
    if not isinstance(points, list) or len(points) < 6 or not isinstance(window, dict):
        return None
    try:
        start, end = (_instant(window[key]) for key in ("start", "end"))
        values = []
        stamps = []
        for point in points:
            if not isinstance(point, dict) or _failed(point):
                return None
            value = point.get("value")
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                return None
            stamp = _instant(point.get("timestamp"))
            if stamps and stamp <= stamps[-1]:
                return None
            if not start <= stamp <= end:
                return None
            stamps.append(stamp)
            values.append(float(value))
        step = window.get("step_seconds")
        expected_points = (
            int(round((end - start) / step)) + 1
            if isinstance(step, (int, float)) and not isinstance(step, bool) and math.isfinite(step) and step > 0
            else 0
        )
        contiguous = all(
            abs(right - left - step) < 0.001
            for left, right in zip(stamps, stamps[1:], strict=False)
        )
        if (
            not _expected_window(start, end, query)
            or expected_points != len(points)
            or not contiguous
            or data.get("latest") != points[-1].get("value")
        ):
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    baseline = median(values[:3])
    peak = max(values[3:-2])
    recent = median(values[-3:])
    if baseline <= 0:
        threshold = max(1e-9, peak * 0.5)
    else:
        threshold = max(baseline * 2, baseline + 1e-9)
    if peak < threshold or recent > baseline * 1.25 or values[-1] >= peak:
        return None
    return {
        "service": name,
        "ref": ref,
        "kind": "latency_recovery",
        "metric": "latency_p95",
        "unit": "seconds",
        "baseline": round(baseline, 6),
        "peak": round(peak, 6),
        "latest": round(values[-1], 6),
        "observation": "完整采样窗口的尾部延迟回落至早段水平",
        "counter_evidence": "这只反驳持续性延迟异常，不能证明故障原因或恢复完成。",
    }


def mechanism_observations(evidence: Any, scope: str, catalog: Any) -> dict[str, Any]:
    """Return bounded independent observations for one manual-scan scope."""
    if not isinstance(scope, str) or not scope.strip() or not isinstance(evidence, list) or len(evidence) > 64:
        return {}
    if not isinstance(catalog, dict):
        return {}
    refs = Counter(row.get("evidence_ref") for row in evidence if isinstance(row, dict))
    populations: set[bool] = set()
    signals: list[dict[str, Any]] = []
    for row in evidence:
        try:
            if (
                not isinstance(row, dict)
                or row.get("task_scope") != scope
                or row.get("success") is not True
                or row.get("evidence_type") not in ("log", "metric")
                or row.get("source")
                != {"log": "query_service_logs", "metric": "query_service_metric"}[row["evidence_type"]]
            ):
                continue
            ref, query = row.get("evidence_ref"), row.get("query")
            if not isinstance(ref, str) or not _ID.fullmatch(ref) or refs[ref] != 1:
                continue
            if not isinstance(query, dict) or not _ID.fullmatch(query.get("service_name", "")):
                continue
            name = query["service_name"]
            if name not in catalog:
                continue
            layers = evidence_response_layers(row)
            if not layers or any(_failed(layer) for layer in layers):
                continue
            data = layers[-1]
            if data.get("service_name") != name or data.get("success") is not True:
                continue
            meta = evidence_metadata(row)
            if meta.services != {name}:
                continue
            demo = is_demo_source(data) or is_demo_source(row)
            if not demo and (meta.invalid or "synthetic_fixture" in meta.markers):
                continue
            populations.add(demo)
            if row["evidence_type"] == "log":
                signals.extend(_log_signals(data, name, ref, demo, query))
            elif row["evidence_type"] == "metric":
                item = _latency_recovery(data, name, ref, query)
                if item:
                    signals.append(item)
        except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError, RecursionError, OSError):
            continue
    if len(populations) != 1 or not signals:
        return {}
    # Stable order and a hard output ceiling keep optional hints predictable.
    signals = sorted(signals, key=lambda item: (item["service"], item["ref"], item["kind"]))[:8]
    packet = {
        "is_demo": populations.pop(),
        "signals": signals,
        "limitations": "独立结构化观测仅作线索，反证和时序仍需人工核对，演练数据不可确诊。",
    }
    encoded = json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return packet if len(encoded) <= 4096 else {}


# A descriptive alias keeps callers readable while retaining one implementation.
extract_mechanism_observations = mechanism_observations
