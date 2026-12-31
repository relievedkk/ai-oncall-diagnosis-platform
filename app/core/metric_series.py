"""One set of Prometheus grid and aggregation rules for the UI and the agent."""

from __future__ import annotations

import math
from statistics import median
from typing import Any

from app.core.evidence import is_demo_source

# Rates of requests and resource amounts add. A ratio or quantile does not.
# For up, a single failed target must remain visible.
REDUCERS = {
    "up": min,
    "request_rate": math.fsum,
    "latency_p95": max,
    "error_rate": max,
    "cpu": math.fsum,
    "memory": math.fsum,
}
MAX_SERIES = 32
MAX_BYTES = 256 * 1024
MAX_INTERVALS = 1440


def recent_change(points: list[float | None]) -> dict[str, float | int | None] | None:
    """Compare consecutive observations only, without interpolating a gap."""
    tail = points[-27:]
    if len(tail) < 15 or any(v is None or not math.isfinite(v) for v in tail):
        return None
    clean = [value for value in tail if value is not None]
    previous, recent = clean[:-3], clean[-3:]
    baseline = median(previous)
    current = median(recent)
    if not math.isfinite(baseline) or not math.isfinite(current):
        return None
    change = (current / baseline - 1) * 100 if baseline else None
    return {
        "baseline_points": len(previous),
        "baseline_median": baseline,
        "recent_median": current,
        "change_percent": round(change, 2)
        if change is not None and math.isfinite(change)
        else None,
    }


def _number(raw: Any) -> float:
    if isinstance(raw, bool) or not isinstance(raw, str | int | float):
        raise ValueError("invalid Prometheus number")
    return float(raw)


def _sample(metric: str, raw: Any) -> float | None:
    value = _number(raw)
    if not math.isfinite(value):
        return None
    if (
        value < 0
        or (metric == "up" and value not in (0, 1))
        or (metric == "error_rate" and value > 1)
    ):
        raise ValueError("value outside declared metric domain")
    return value


def summarize_matrix(
    metric: str, payload: dict, start: float, step: int, intervals: int
) -> dict[str, Any]:
    """Reduce complete evaluation slots. Never fill an absent target with zero."""
    if metric not in REDUCERS or step <= 0 or not 0 <= intervals <= MAX_INTERVALS:
        raise ValueError("invalid range or metric")
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise ValueError("unsuccessful Prometheus query")
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("resultType") != "matrix":
        raise ValueError("expected a Prometheus matrix")
    series = data.get("result")
    if not isinstance(series, list):
        raise ValueError("expected a series list")
    demo = is_demo_source(payload) or is_demo_source(data)
    origins = {
        demo or is_demo_source(row) or is_demo_source(row.get("metric"))
        for row in series
        if isinstance(row, dict)
    }
    if len(origins) > 1:
        return {"status": "partial", "is_demo": True, "reason": "mixed_sources"}
    origin = {"is_demo": True} if demo or True in origins else {}
    if len(series) > MAX_SERIES or payload.get("warnings"):
        return {"status": "partial", **origin}

    buckets: list[list[float]] = [[] for _ in range(intervals + 1)]
    labels_seen = set()
    for row in series:
        if not isinstance(row, dict) or not isinstance(row.get("values"), list):
            raise ValueError("invalid series")
        if "metric" in row:
            labels = row["metric"]
            if not isinstance(labels, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in labels.items()
            ):
                raise ValueError("invalid series identity")
            identity = tuple(sorted(labels.items()))
            if identity in labels_seen:
                raise ValueError("duplicate series identity")
            labels_seen.add(identity)
        values = row["values"]
        if len(values) > len(buckets):
            raise ValueError("unexpected point count")
        seen: set[int] = set()
        for pair in values:
            if not isinstance(pair, list | tuple) or len(pair) != 2:
                raise ValueError("invalid sample")
            offset = _number(pair[0]) - start
            if not math.isfinite(offset):
                raise ValueError("invalid sample time")
            slot = round(offset / step)
            # The HTTP API stores millisecond timestamps. Normalize before
            # de-duplication, including numeric and string encodings of one time.
            if not 0 <= slot <= intervals or abs(offset - slot * step) > 0.001001 or slot in seen:
                raise ValueError("duplicate or off-grid sample")
            seen.add(slot)
            value = _sample(metric, pair[1])
            if value is not None:
                buckets[slot].append(value)

    points = [
        REDUCERS[metric](bucket) if bucket and len(bucket) == len(series) else None
        for bucket in buckets
    ]
    if any(p is not None and not math.isfinite(p) for p in points):
        raise ValueError("invalid aggregate")
    current = buckets[-1]
    if points[-1] is not None:
        status = "available"
    elif current:
        status = "partial"
    elif any(buckets):
        status = "stale"
    else:
        status = "no_data"
    return {
        "status": status,
        **origin,
        "recent_change": recent_change(points) if metric != "up" else None,
        "series": len(series),
        "current_series": len(current),
        "up_targets": current.count(1) if metric == "up" and current else None,
        "points": points,
        "latest": points[-1],
        "missing_slots": sum(not bucket for bucket in buckets),
        "partial_slots": sum(0 < len(bucket) < len(series) for bucket in buckets),
    }


def mask_idle_error_rate(errors: dict, traffic: dict) -> None:
    """Only a complete, matching zero-traffic slot justifies suppressing a ratio."""
    if is_demo_source(traffic):
        errors["is_demo"] = True
    if errors.get("status") not in {"available", "no_data", "stale"}:
        return
    if "points" not in traffic or "points" not in errors:
        return
    if len(traffic["points"]) != len(errors["points"]):
        raise ValueError("mismatched traffic grid")
    for index, value in enumerate(traffic["points"]):
        if value == 0:
            errors["points"][index] = None
    if traffic["status"] == "available" and traffic["latest"] == 0:
        errors.update(status="no_traffic", latest=None)
    errors["recent_change"] = recent_change(errors["points"])
