"""Statistical and isolation gates for blind diagnosis reports.

The dashboard may show a point estimate, but a release gate also needs the
sample size, uncertainty and isolation evidence.  This module keeps those
checks deterministic and independent of a model provider.
"""

from __future__ import annotations

import math
from collections.abc import Mapping


def wilson_interval(correct: int, total: int, *, z: float = 1.96) -> tuple[float, float]:
    """Return a two-sided Wilson interval for a binomial proportion."""
    if total < 0 or correct < 0 or correct > total:
        raise ValueError("invalid_binomial_counts")
    if total == 0:
        return (0.0, 0.0)
    p = correct / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total) / denominator
    return (max(0.0, centre - margin), min(1.0, centre + margin))


def _metric(after: Mapping[str, object], name: str) -> tuple[int, int]:
    item = after.get("proposal", {}).get(name, {})
    try:
        correct, total = int(item["n"]), int(item["d"])
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"missing_metric:{name}") from None
    if total <= 0 or correct < 0 or correct > total:
        raise ValueError(f"invalid_metric:{name}")
    return correct, total


def build_guard_report(
    report: Mapping[str, object],
    *,
    minimum_cases: int = 30,
    required_rate: float = 0.90,
    require_content_overlap_check: bool = True,
) -> dict[str, object]:
    """Add confidence intervals and a conservative production eligibility gate."""
    n = int(report.get("n", 0))
    isolation = report.get("isolation", {})
    metrics: dict[str, dict[str, object]] = {}
    after = report.get("after", {})
    for name in ("service", "mechanism", "joint"):
        correct, total = _metric(after, name)
        low, high = wilson_interval(correct, total)
        metrics[name] = {
            "correct": correct,
            "total": total,
            "rate": correct / total,
            "wilson_95": [low, high],
            "meets_point_target": correct / total >= required_rate,
            "meets_lower_bound": low >= required_rate,
        }
    execution = report.get("execution", {}).get("after", {})
    execution_ok = int(execution.get("success", execution.get("n", 0)))
    execution_total = int(execution.get("total", execution.get("d", n)) or n)
    content_checked = bool(isolation.get("content_overlap_checked", False))
    content_overlap = isolation.get("content_overlap")
    isolation_ok = bool(isolation.get("passed", False)) and (
        not require_content_overlap_check or (content_checked and content_overlap == 0)
    )
    eligible = (
        n >= minimum_cases
        and isolation_ok
        and all(item["meets_lower_bound"] for item in metrics.values())
        and execution_total > 0
        and execution_ok == execution_total
    )
    return {
        "schema": "oncall.accuracy.guard.v1",
        "n": n,
        "minimum_cases": minimum_cases,
        "required_rate": required_rate,
        "metrics": metrics,
        "execution": {
            "success": execution_ok,
            "total": execution_total,
            "rate": execution_ok / execution_total if execution_total else 0.0,
        },
        "isolation": {
            "passed": bool(isolation.get("passed", False)),
            "content_overlap_checked": content_checked,
            "content_overlap": content_overlap,
            "eligible": isolation_ok,
        },
        "production_eligible": eligible,
        "reasons": [
            *([] if n >= minimum_cases else ["sample_below_minimum"]),
            *([] if isolation_ok else ["isolation_incomplete"]),
            *(
                []
                if all(item["meets_lower_bound"] for item in metrics.values())
                else ["confidence_lower_bound_below_target"]
            ),
            *([] if execution_total > 0 and execution_ok == execution_total else ["execution_not_full_success"]),
        ],
    }
