"""HTTP counter interpretation shared by the live SLI and offline replays."""

from __future__ import annotations

import math
import re
from decimal import Decimal
from typing import TYPE_CHECKING

from app.core.evidence import PROVENANCE_LABELS, is_demo_source

if TYPE_CHECKING:
    from app.services.catalog_schema import Availability

MAX_ROWS = 600


def budget(total, bad, target, minimum):
    if not total:
        return {"state": "no_data", "actual": None, "remaining": None, "burn": None}
    allowed = Decimal(str(total)) * (100 - Decimal(str(target))) / 100
    remaining = allowed - Decimal(str(bad))
    return {
        "state": "insufficient" if total < minimum else "exhausted" if remaining < 0 else "ok",
        "actual": round((total - bad) * 100 / total, 5),
        "remaining": float(remaining),
        "burn": round(float(Decimal(str(bad)) / allowed), 4),
    }


def availability_query(job: str, policy: Availability, days: int) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", job):
        raise ValueError("invalid catalog job")
    if type(days) is not int or not 1 <= days <= 90:
        raise ValueError("invalid SLI window")
    if policy.status_label in PROVENANCE_LABELS:
        raise ValueError("ambiguous HTTP status label")
    grouping = ", ".join((policy.status_label, *PROVENANCE_LABELS))
    return f'sum by ({grouping}) (increase({policy.counter}{{job="{job}"}}[{days}d]))'


def _value(number) -> float:
    if isinstance(number, bool) or not isinstance(number, (str, int, float)):
        raise ValueError("invalid HTTP counter")
    result = float(number)
    if not math.isfinite(result) or not 0 <= result <= 1e18:
        raise ValueError("invalid HTTP counter")
    return result


def parse_availability(payload: dict, policy: Availability) -> dict:
    """Report non-5xx ratio separately from 4xx and connection closure codes."""
    if (
        not isinstance(payload, dict)
        or payload.get("status") != "success"
        or payload.get("warnings")
    ):
        raise ValueError("unsuccessful or partial HTTP counter query")
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("resultType") != "vector":
        raise ValueError("expected HTTP counter vector")
    rows = data.get("result")
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise ValueError("invalid HTTP vector size")

    demo = is_demo_source(payload) or is_demo_source(data)
    origins = set()
    series = set()
    instants = set()
    codes: dict[str, list[float]] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("metric"), dict):
            raise ValueError("missing HTTP counter identity")
        labels = row["metric"]
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in labels.items()):
            raise ValueError("invalid HTTP counter labels")
        code = labels.get(policy.status_label)
        if not isinstance(code, str) or not re.fullmatch("[1-5][0-9]{2}", code):
            raise ValueError("invalid status code")
        identity = tuple(sorted(labels.items()))
        if identity in series:
            raise ValueError("duplicate HTTP counter series")
        series.add(identity)
        sample = row.get("value")
        if not isinstance(sample, (tuple, list)) or len(sample) != 2:
            raise ValueError("invalid HTTP counter sample")
        instants.add(_value(sample[0]))
        if len(instants) != 1:
            raise ValueError("mismatched HTTP evaluation times")
        origins.add(demo or is_demo_source(row) or is_demo_source(labels))
        codes.setdefault(code, []).append(_value(sample[1]))

    if len(origins) > 1:
        # Never silently keep one population and report a budget for it.
        return {"state": "unavailable", "reason": "mixed_sources", "is_demo": True}
    counts = {k: math.fsum(v) for k, v in codes.items()}
    classes = {
        f"{prefix}xx": math.fsum(v for k, v in counts.items() if k.startswith(prefix))
        for prefix in "12345"
    }
    total, bad = math.fsum(classes.values()), classes["5xx"]
    result = {
        "total": total,
        "bad": bad,
        "target": policy.target_percent,
        "minimum": policy.minimum_requests,
        "by_class": classes,
        "special_statuses": {code: counts.get(code, 0.0) for code in ("444", "499")},
        **budget(total, bad, policy.target_percent, policy.minimum_requests),
    }
    if demo or True in origins:
        result.update(state="demo", is_demo=True, remaining=None, burn=None)
    return result
