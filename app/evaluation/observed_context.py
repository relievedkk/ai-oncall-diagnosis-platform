"""Descriptive, service-local RE2 metric context. No labels or diagnostic permissions."""

import math
from statistics import median

from app.core.single_pass import make_window

# Only exact series names are comparable. In particular, disk I/O is not disk wait,
# and neither request errors nor retransmissions are a packet-loss measurement.
_COLUMNS = {
    "cpu": "cpu",
    "mem": "mem",
    "socket": "socket",
    "diskio": "disk",
    "workload": "workload",
    "latency-50": "p50",
    "latency-90": "p90",
    "error": "error",
    "packet_loss": "loss",
}

Observation = dict[str, int | float | bool | None]


def _ratio(value, reference):
    if value is None or not reference:
        return None
    ratio = value / reference
    return float(f"{ratio:.4g}") if math.isfinite(ratio) else None


def _describe(before, after, width) -> Observation | None:
    baseline = [x for x in before if math.isfinite(x)]
    observed = [x for x in after if math.isfinite(x)]
    if len(baseline) < 0.75 * len(before) or len(observed) < 0.75 * len(after):
        return None

    center = median(baseline)
    post = median(observed)
    mad = median(abs(x - center) for x in baseline)
    # A relative floor protects nearly constant gauges from tiny numeric drift.
    threshold = max(4 * mad, 0.15 * center)

    def direction(x):
        if not math.isfinite(x):
            return None
        if abs(x - center) <= threshold:
            return 0
        return 1 if x > center else -1

    signs = [direction(x) for x in after]
    # Do not join two observations across missing time, or count isolated spikes.
    runs = {
        i
        for i, sign in enumerate(signs)
        if sign and ((i and signs[i - 1] == sign) or (i + 1 < len(signs) and signs[i + 1] == sign))
    }
    net = sum(signs[i] for i in runs)
    dominant = 1 if net > 0 else -1 if net < 0 else 0
    matches = [i for i in runs if signs[i] == dominant]
    onset = None
    if matches:
        first = min(matches)
        previous = signs[first - 1] if first else direction(before[-1])
        if previous == 0:
            onset = first * width

    return {
        "fold": _ratio(post, center),
        "dir": dominant,
        "pct": round(100 * len(matches) / len(after)),
        "on": onset,
        "peer": None,
        "new": center == 0 and dominant == 1,
        "back": None if None in signs[-2:] else bool(matches) and signs[-2:] == [0, 0],
    }


def observe_context(view) -> dict[str, dict[str, Observation]]:
    """Summarize only visible metrics within five minutes either side of the incident.

    Omit families without sufficient observations. Each fold is the ratio of post
    to pre medians of time bins. Peer divides fold by the median fold of other
    services with the same metric. Undefined ratios are null. New flags a rise
    from a zero median. Dir is the dominant persistent departure (+1/-1, 0 for
    none or tied), pct its share of all post bins, on the first such bin's offset
    in seconds if bounded by a normal bin, back a return to baseline at the end.

    Compare workload for demand shifts and p90 against p50 for tail widening.
    An increase in errors or latency does not establish loss or a local cause.
    """
    import numpy as np
    import pandas as pd

    window = make_window(view)
    result: dict[str, dict[str, Observation]] = {service: {} for service in view.services}
    frame = view.m
    columns = {
        f"{service}_{suffix}": (service, family)
        for service in result
        for suffix, family in _COLUMNS.items()
        if f"{service}_{suffix}" in frame
    }
    if not columns:
        return result

    time = pd.to_numeric(frame["time"], errors="coerce")
    valid = time.between(window.start, window.end) & ~time.duplicated(keep=False)
    offsets = time[valid] - window.incident
    if len(offsets) < 8:
        return result
    cadence = max(1, round(float(offsets.sort_values().diff().median())))
    left = window.incident - window.start
    right = min(300, window.end - window.incident + 1)
    # RE2 commonly repeats observations at 1 Hz. Avoid treating those rows as
    # independent votes. Keep shorter bins for short windows, never below cadence.
    width = max(cadence, min(15, min(left, right) // 6))
    pre, post = left // width, right // width
    if min(pre, post) < 4:
        return result

    values = frame.loc[valid, list(columns)]
    try:
        numbers = values.to_numpy(dtype=float, na_value=np.nan)
    except (ValueError, TypeError):
        numbers = values.apply(pd.to_numeric, errors="coerce").to_numpy(
            dtype=float, na_value=np.nan
        )
    clean = pd.DataFrame(np.where(np.isfinite(numbers) & (numbers >= 0), numbers, np.nan))
    grouped = clean.groupby((offsets.to_numpy() // width).astype(int))
    bins = grouped.median().where(grouped.count() >= 0.5 * width / cadence)
    rows = bins.reindex(range(-pre, post)).to_numpy().T

    peers = {}
    for (service, family), row in zip(columns.values(), rows, strict=True):
        data = _describe(row[:pre].tolist(), row[pre:].tolist(), width)
        if data is not None:
            result[service][family] = data
            if data["fold"] is not None:
                peers.setdefault(family, {})[service] = data["fold"]
    for family, folds in peers.items():
        for service, fold in folds.items():
            others = [x for name, x in folds.items() if name != service]
            if others:
                result[service][family]["peer"] = _ratio(fold, median(others))
    return result
