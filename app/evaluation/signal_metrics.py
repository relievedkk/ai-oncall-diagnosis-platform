"""Replay public signals using the same metric grid and error filter as the application."""

from __future__ import annotations

import csv
import io
import json
import math
from collections import Counter, defaultdict, deque
from datetime import datetime
from typing import Any

from app.core.log_signals import select_service_errors
from app.core.metric_series import recent_change
from app.services.observability import INTERVALS, _summarize

STEP = 300
THRESHOLD = 50  # exploratory comparison only, never an operational alert rule


def _time(value: str) -> int:
    # Both NAB streams and labels use the same unzoned time axis. Do not convert
    # to the computer's local time, which can create extra daylight-saving gaps.
    return int((datetime.fromisoformat(value) - datetime(1970, 1, 1)).total_seconds())


def _cpu_windows(rows: dict[int, float]) -> tuple[int, int, int]:
    """Check every real CPU point and each missing grid slot against the live reducer."""
    start, end = min(rows), max(rows)
    if end < start or end - start > 86400 * 365 or any((ts - start) % STEP for ts in rows):
        raise ValueError("unexpected CloudWatch CPU grid")
    window_count = gaps = 0
    starts = set(range(start, end - INTERVALS * STEP + 1, (INTERVALS + 1) * STEP))
    # Include the last samples and end a window at each missing grid instant.
    starts.add(end - INTERVALS * STEP)
    for stamp in range(start, end + 1, STEP):
        if stamp not in rows:
            starts.add(stamp - INTERVALS * STEP)
            gaps += 1
    for begin in sorted(starts):
        times = [begin + i * STEP for i in range(INTERVALS + 1)]
        series = {"values": [[ts, str(rows[ts])] for ts in times if ts in rows]}
        payload = {"status": "success", "data": {"resultType": "matrix", "result": [series]}}
        measured = _summarize("cpu", payload, begin, STEP)
        expected = [rows.get(ts) for ts in times]
        status = (
            "available"
            if expected[-1] is not None
            else ("stale" if any(v is not None for v in expected) else "no_data")
        )
        if (
            measured["points"] != expected
            or measured["latest"] != expected[-1]
            or measured["status"] != status
            or measured["missing_slots"] != expected.count(None)
        ):
            raise ValueError("a real CPU sample was changed, dropped, or filled in")
        window_count += 1
    return window_count, gaps, len(rows)


def _trend_checks(points: list[tuple[int, float | None]]) -> list[tuple[int, bool, bool]]:
    """Predict without receiving labels. Compare a final point and a three-point median."""
    tail: deque[float | None] = deque(maxlen=27)
    previous_time = None
    output = []
    for ts, value in points:
        if previous_time is not None and ts - previous_time != STEP:
            tail.clear()
        previous_time = ts
        tail.append(value)
        if len(tail) < 27:
            continue
        change = recent_change(list(tail))
        if not change or value is None or not change["baseline_median"]:
            continue
        base = change["baseline_median"]
        single = abs(value / base - 1) * 100 >= THRESHOLD
        smooth = abs(change["recent_median"] / base - 1) * 100 >= THRESHOLD
        output.append((ts, single, smooth))
    return output


def _compare(rows: list[tuple[int, bool, bool]], windows: list[tuple[int, int]]) -> dict:
    evaluated, single, smooth = set(), set(), set()
    outside = single_outside = smooth_outside = 0
    for stamp, one, three in rows:
        overlapped = {i for i, (a, b) in enumerate(windows) if a <= stamp <= b}
        evaluated.update(overlapped)
        if not overlapped:
            outside += 1
            single_outside += int(one)
            smooth_outside += int(three)
        if one:
            single.update(overlapped)
        if three:
            smooth.update(overlapped)
    return {
        "windows": len(windows),
        "eligible_windows": len(evaluated),
        "eligible_points": len(rows),
        "outside_points": outside,
        "single_hits": len(single),
        "median_hits": len(smooth),
        "single_outside": single_outside,
        "median_outside": smooth_outside,
    }


def metric_report(inputs: dict[str, bytes]) -> dict[str, Any]:
    labels = json.loads(inputs["combined_windows.json"])
    summary = Counter()
    details = []
    for name in sorted(key for key in inputs if key.endswith(".csv")):
        groups: dict[int, list[float]] = defaultdict(list)
        data = csv.DictReader(io.StringIO(inputs[name].decode("utf-8-sig")))
        if data.fieldnames != ["timestamp", "value"]:
            raise ValueError("unexpected metric schema")
        previous_time = None
        for row in data:
            stamp, value = _time(row["timestamp"]), float(row["value"])
            if not math.isfinite(value) or (previous_time is not None and stamp < previous_time):
                raise ValueError("unsorted or nonfinite CloudWatch data")
            groups[stamp].append(value)
            previous_time = stamp
        if not groups:
            raise ValueError("empty metric file")
        # Exclude every ambiguous instant, even if the values are repeated verbatim.
        points = [(ts, values[0] if len(values) == 1 else None) for ts, values in groups.items()]
        predictions = _trend_checks(points)
        windows = [(_time(a), _time(b)) for a, b in labels["realAWSCloudwatch/" + name]]
        if any(a > b or b < points[0][0] or a > points[-1][0] for a, b in windows):
            raise ValueError("invalid reference window")
        stats = _compare(predictions, windows)
        stats.update(
            {
                "rows": sum(map(len, groups.values())),
                "duplicate_rows": sum(len(v) - 1 for v in groups.values()),
                "conflicting_instants": sum(len(set(v)) > 1 for v in groups.values()),
                "irregular_intervals": sum(
                    b[0] - a[0] != STEP for a, b in zip(points, points[1:], strict=False)
                ),
            }
        )
        if "_cpu_utilization_" in name:
            if any(len(v) != 1 for v in groups.values()):
                raise ValueError("duplicate CPU observation")
            windows_run, gaps, samples = _cpu_windows({ts: v[0] for ts, v in groups.items()})
            stats.update(cpu_windows=windows_run, cpu_gaps=gaps, cpu_points=samples, cpu_series=1)
        summary.update(stats)
        details.append({"name": name.removesuffix(".csv"), **stats})
    return {
        **summary,
        "series_count": len(details),
        "threshold_percent": THRESHOLD,
        "series": details,
        "passed": len(details) == 17 and summary["cpu_points"] > 0 and summary["windows"] > 0,
    }


def log_report(raw: bytes) -> dict[str, Any]:
    """Never put the first-column ground truth in a record passed to the log filter."""
    truth, records = set(), []
    for index, line in enumerate(raw.decode("utf8").splitlines()):
        fields = line.split(maxsplit=9)
        if len(fields) != 10:
            raise ValueError("unrecognized BGL row")
        if fields[0] != "-":
            truth.add(index)
        records.append({"service": "bgl", "level": fields[8], "message": fields[9], "index": index})
    selected, grouping = select_service_errors(records, "bgl", len(records))
    actual = {item["index"] for item in selected}
    expected = {
        i for i, row in enumerate(records) if row["level"] in {"ERROR", "FATAL", "CRITICAL"}
    }
    return {
        "rows": len(records),
        "labeled_alerts": len(truth),
        "severity_matches": len(actual),
        "matched_alerts": len(actual & truth),
        "non_alert_matches": len(actual - truth),
        "missed_alerts": len(truth - actual),
        **grouping,
        "passed": bool(actual and truth) and actual == expected and len(actual) == len(selected),
    }
