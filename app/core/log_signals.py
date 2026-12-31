"""Service-scoped log filtering and descriptive grouping, independent of incident labels."""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

from app.core.evidence import is_demo_source

# Keep short codes (such as 404 vs 503). Long IDs, addresses and timestamps
# often vary for the same symptom. No matched message goes into group metadata.
_VARIABLE = re.compile(
    r"\b(?:0x[0-9a-f]+|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|"
    r"(?:\d{1,3}\.){3}\d{1,3}|[0-9a-f]{12,}|\d{4,})\b",
    re.IGNORECASE,
)
LEVELS = frozenset({"ERROR", "FATAL", "CRITICAL"})


def _fields(record: dict[str, Any]) -> tuple[str, str, str, bool]:
    raw = record.get("LogJson", record)
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, dict):
        raise ValueError("invalid structured log")
    service, level, message = raw.get("service"), raw.get("level"), raw.get("message")
    if not all(isinstance(v, str) and v.strip() for v in (service, level, message)):
        raise ValueError("missing service, level or message")
    return service, level.strip().upper(), message, is_demo_source(record) or is_demo_source(raw)


def select_service_errors(
    records: list[dict[str, Any]],
    service: str,
    limit: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Recheck vendor results locally, including official SearchLog envelopes."""
    selected = []
    groups: Counter[tuple[str, str]] = Counter()
    levels: Counter[str] = Counter()
    out_of_scope = 0
    contains_demo = False
    for record in records:
        name, level, message, demo = _fields(record)
        if name != service or level not in LEVELS:
            out_of_scope += 1
            continue
        if len(selected) == limit:
            continue
        selected.append(record)
        contains_demo |= demo
        levels[level] += 1
        signature = _VARIABLE.sub("#", " ".join(message.split()))
        groups[(level, signature)] += 1
    return selected, {
        **({"is_demo": True} if contains_demo else {}),
        "level_counts": dict(sorted(levels.items())),
        "pattern_count": len(groups),
        "largest_pattern": max(groups.values(), default=0),
        "excluded_count": out_of_scope,
    }
