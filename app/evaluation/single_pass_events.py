"""Local log-template time series; log content is data, never authority."""

import json
import math
import re
import sys
from numbers import Real

from app.core.data_safety import redact_sensitive
from app.core.single_pass import fact_for

_HIDDEN = re.compile(r"root_cause[_ :]|fault.?injection|chaos.mesh|stress.ng", re.I)
_EVENTS = (
    ("memory_allocation", r"outofmemory|oomkilled|out of memory|allocation failure"),
    ("gc", r"garbage collect|\bGC pause\b"),
    ("disk_error", r"\bEIO\b|I/O error|input/output error|read.only file system"),
    ("socket_limit", r"\bEMFILE\b|\bENFILE\b|too many open files|socket.*exhaust"),
    ("packet_loss", r"packet loss|packets? dropped|retransmi"),
    ("timeout", r"timeout|timed? out|deadline exceeded"),
    ("connection_error", r"connection (?:reset|refused)|ECONNRESET|ECONNREFUSED|broken pipe"),
    ("retry", r"\bretry|retrying"),
    ("error_event", r"\bERROR\b|\bFATAL\b|\bexception\b"),
)
_PATTERNS = [(name, re.compile(pattern, re.I)) for name, pattern in _EVENTS]
_CODES = {
    "ENOMEM": "memory_allocation",
    "EIO": "disk_error",
    "EROFS": "disk_error",
    "EMFILE": "socket_limit",
    "ENFILE": "socket_limit",
    "packet_drop": "packet_loss",
    "retransmit": "packet_loss",
    "oom": "memory_allocation",
    "oom_killed": "memory_allocation",
}
_ERRNO = re.compile(r"\b(?:errno|error_code)\s*[=:]\s*(EIO|EROFS|EMFILE|ENFILE|ENOMEM)\b")


def _template(text):
    text = str(redact_sensitive(text))[:2000]
    text = re.sub(r"\b[0-9a-f]{8}(?:-[0-9a-f]+)+\b", "<id>", text, flags=re.I)
    text = re.sub(r"\b\d+(?:\.\d+)*\b", "<n>", text)
    return text[:240]


def _classify(text):
    specific, event = False, None
    literal_match = _ERRNO.search(text)
    literal_errno = literal_match.group(1) if literal_match else None
    if text.lstrip().startswith("{"):
        try:
            record = json.loads(text)
            if isinstance(record, dict):
                for key in ("errno", "event_type", "event", "code"):
                    code = record.get(key)
                    if isinstance(code, str) and code in _CODES:
                        event, specific = _CODES[code], True
                        break
        except (ValueError, RecursionError):
            pass
    event = (
        event
        or (_CODES[literal_errno] if literal_errno else None)
        or next((name for name, pattern in _PATTERNS if pattern.search(text)), "template_shift")
    )
    template = _template(text)
    return event, specific, literal_errno, template


class WindowClassifications:
    """A bounded per-audit cache of parsing only. Never cache selection or counts."""

    def __init__(self, *, max_items=65536, max_bytes=24 * 1024 * 1024):
        self._entries = {}
        self._remaining = max_bytes
        self._limit = max_items

    def __call__(self, text):
        result = self._entries.get(text)
        if result is None:
            result = _classify(text)
            # Retain earlier entries when saturated: sequential scans over
            # shifted windows would evict one another from an LRU.
            if len(self._entries) < self._limit and self._remaining > 0:
                size = sys.getsizeof(text) + sys.getsizeof(result) + sys.getsizeof(result[-1]) + 96
                if size <= self._remaining:
                    self._entries[text] = result
                    self._remaining -= size
        return result


def log_facts(view, window, *, timestamp_unit="seconds", classifications=None):
    scales = {
        "seconds": 1,
        "milliseconds": 1000,
        "microseconds": 1_000_000,
        "nanoseconds": 1_000_000_000,
    }
    if timestamp_unit not in scales:
        raise ValueError("unknown_log_timestamp_unit")
    if view.l.empty:
        return (
            fact_for(view.case_id, window, "", "logs", "coverage", {"status": "not_available"}),
        )
    groups = {}
    counts = {
        "status": "present",
        "visible_rows": 0,
        "unmatched_services": 0,
        "excluded_control_rows": 0,
        "oversized_rows": 0,
        "raw_rows": len(view.l),
        "invalid_timestamp_rows": 0,
        "window_rows": 0,
        "outside_window_rows": 0,
        "processed_rows": 0,
    }

    def normalize(value):
        if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value):
            return float("nan")
        return float(value) / scales[timestamp_unit]

    import numpy as np
    import pandas as pd

    # No implicit numeric conversion of booleans or string timestamps. Fast-path
    # numeric columns, including nullable parquet types, without copying messages.
    raw = view.l.timestamp
    if pd.api.types.is_float_dtype(raw.dtype) or pd.api.types.is_integer_dtype(raw.dtype):
        stamps = raw.to_numpy(dtype="float64", na_value=np.nan) / scales[timestamp_unit]
    else:
        stamps = raw.map(normalize).to_numpy(dtype="float64", na_value=np.nan)
    valid = np.isfinite(stamps)
    counts["invalid_timestamp_rows"] = int((~valid).sum())
    if not valid.any():
        raise ValueError("log_timestamps_unusable")
    inside = valid & (stamps >= window.start) & (stamps <= window.end)
    counts["window_rows"] = counts["visible_rows"] = int(inside.sum())
    counts["outside_window_rows"] = int(valid.sum()) - counts["window_rows"]
    counts["timestamp_unit"] = timestamp_unit
    counts["status"] = "present" if counts["window_rows"] else "no_data"
    messages = view.l.loc[inside, "message"].to_numpy(dtype=object)
    if classifications is None:
        # A high-cardinality window rarely benefits from keeping raw text.
        sample = messages[:512]
        repeated = len({str(v) for v in sample}) < 0.9 * len(sample)
        classify = (
            WindowClassifications(max_items=8192, max_bytes=4 * 1024 * 1024)
            if repeated
            else _classify
        )
    else:
        classify = classifications
    containers = {}
    for timestamp, container, message in zip(
        stamps[inside].tolist(),
        view.l.loc[inside, "container_name"].to_numpy(dtype=object),
        messages,
        strict=True,
    ):
        container = str(container)
        if container not in containers:
            parts = set(container.split("_")) | {container}
            matched = [s for s in view.services if s in parts]
            containers[container] = matched[0] if len(matched) == 1 else None
        service = containers[container]
        if service is None:
            counts["unmatched_services"] += 1
            continue
        text = str(message)
        if _HIDDEN.search(container) or _HIDDEN.search(text):
            counts["excluded_control_rows"] += 1
            continue
        if len(text) > 4096:
            counts["oversized_rows"] += 1
            text = text[:4096]
        counts["processed_rows"] += 1
        event, specific, literal_errno, template = classify(text)
        key = (service, event, specific, literal_errno, template)
        group = groups.get(key)
        if group is None:
            group = groups[key] = {
                "before_count": 0,
                "after_count": 0,
                "before_buckets": set(),
                "after_buckets": set(),
                "specific": False,
                "first_after": None,
                **({"literal_errno": literal_errno} if literal_errno else {}),
            }
        period = "before" if timestamp < window.incident else "after"
        group[period + "_count"] += 1
        group[period + "_buckets"].add(int((timestamp - window.incident) // 5))
        group["specific"] |= specific
        if period == "after":
            group["first_after"] = min(group["first_after"] or timestamp, timestamp)
    # Aggregate every recognized event before capping optional normal templates.
    # Separate structured and keyword observations so repetition cannot upgrade semantics.
    aggregated = {}
    for (service, event, _specific, _literal_errno, template), group in groups.items():
        if event == "template_shift":
            aggregated[(service, event, template)] = group
            continue
        key = (
            service,
            event,
            "structured"
            if group["specific"]
            else "literal:" + group["literal_errno"]
            if group.get("literal_errno")
            else "keyword",
        )
        target = aggregated.setdefault(
            key,
            {
                "before_count": 0,
                "after_count": 0,
                "before_buckets": set(),
                "after_buckets": set(),
                "specific": group["specific"],
                "first_after": None,
                "templates": [],
                **({"literal_errno": group["literal_errno"]} if group.get("literal_errno") else {}),
            },
        )
        for period in ("before", "after"):
            target[period + "_count"] += group[period + "_count"]
            target[period + "_buckets"].update(group[period + "_buckets"])
        if group["first_after"] is not None:
            target["first_after"] = min(
                target["first_after"] or group["first_after"], group["first_after"]
            )
        target["templates"].append(template)
    facts = []
    for service in view.services:
        selected = [(key, g) for key, g in aggregated.items() if key[0] == service]
        selected.sort(
            key=lambda item: (
                not item[1]["specific"],
                item[0][1] == "template_shift",
                -len(item[1]["after_buckets"]),
                item[0][1],
                item[0][2],
            )
        )
        counts.setdefault("omitted_templates", 0)
        events = [item for item in selected if item[0][1] != "template_shift"]
        normal = [item for item in selected if item[0][1] == "template_shift"]
        counts["omitted_templates"] += max(0, len(normal) - 16)
        for (_, event, template), group in events + normal[:16]:
            template = min(group["templates"]) if "templates" in group else template
            data = {
                **{k: v for k, v in group.items() if k != "templates"},
                "before_buckets": len(group["before_buckets"]),
                "after_buckets": len(group["after_buckets"]),
                "template": template,
                "excerpt": template[:160],
                "untrusted_text": True,
                "template_count": len(group.get("templates", [template])),
                "request_normalization": "unavailable_without_request_semantics",
            }
            data["new_event"] = bool(data["after_count"] and not data["before_count"])
            facts.append(fact_for(view.case_id, window, service, "logs", event, data))
    if counts["window_rows"] != (
        counts["processed_rows"] + counts["unmatched_services"] + counts["excluded_control_rows"]
    ):
        raise ValueError("log_row_accounting_mismatch")
    counts["generated_facts"] = len(facts)
    if counts["processed_rows"] and not facts:
        raise ValueError("log_fact_extraction_empty")
    facts.append(fact_for(view.case_id, window, "", "logs", "coverage", counts))
    return tuple(facts)
