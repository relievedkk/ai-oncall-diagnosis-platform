"""Audit the frozen RE2 54/36 split, after independent commitment verification.

This module accepts in-memory tables only. The caller owns retirement and file
hash verification. Anonymous case IDs are scoped to each split and intentionally
reused, so isolation checks use original cases, groups and closed time windows.
"""

import hashlib
import re
from collections import Counter
from itertools import combinations, product
from numbers import Integral

import pandas as pd

from app.core.single_pass import FAULTS, canonical

_SYSTEMS = ("ob", "ss", "tt")
_STRATA = tuple(product(_SYSTEMS, FAULTS))
_FIELDS = (
    "case_id",
    "case",
    "suite",
    "system",
    "root_cause_service",
    "fault",
    "time_start",
    "time_end",
)
_SHA256 = re.compile("[0-9a-f]{64}")


def _ids(count):
    return [f"case-{i:03}" for i in range(1, count + 1)]


def _checked_rows(frame, per_stratum):
    count = len(_STRATA) * per_stratum
    if (
        not isinstance(frame, pd.DataFrame)
        or not frame.columns.is_unique
        or not set(_FIELDS).issubset(frame.columns)
        or len(frame) != count
    ):
        raise ValueError("invalid_split_scope")
    columns = [*_FIELDS]
    if "content_sha256" in frame.columns:
        columns.append("content_sha256")
    rows = frame[columns].to_dict("records")
    for row in rows:
        if not all(
            isinstance(row[k], str) and row[k] and row[k].strip() == row[k] for k in _FIELDS[:6]
        ):
            raise ValueError("invalid_split_label")
        if row["suite"] != "RE2" or (row["system"], row["fault"]) not in _STRATA:
            raise ValueError("invalid_split_stratum")
        start, end = row["time_start"], row["time_end"]
        if (
            not all(isinstance(x, Integral) and not isinstance(x, bool) for x in (start, end))
            or start > end
        ):
            raise ValueError("invalid_split_window")
        if "content_sha256" in row:
            value = row["content_sha256"]
            if not isinstance(value, str) or not _SHA256.fullmatch(value):
                raise ValueError("invalid_content_digest")
    if {row["case_id"] for row in rows} != set(_ids(count)):
        raise ValueError("invalid_split_aliases")
    if len({row["case"] for row in rows}) != count:
        raise ValueError("duplicate_source_case")
    if Counter((r["system"], r["fault"]) for r in rows) != dict.fromkeys(_STRATA, per_stratum):
        raise ValueError("unbalanced_split_strata")
    return rows


def _verify_binding(manifest, rows):
    ids = _ids(len(rows))
    if (
        not isinstance(manifest, dict)
        or manifest.get("cases") != [{"case_id": cid, "case": cid} for cid in ids]
        or "content_sha256" not in rows[0]
    ):
        raise ValueError("invalid_holdout_manifest")
    actual = {row["case_id"]: row["content_sha256"] for row in rows}
    if len(set(actual.values())) != len(ids) or actual != manifest.get("content_sha256"):
        raise ValueError("holdout_content_mismatch")
    revision = manifest.get("source_revision")
    if not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("invalid_source_revision")
    identity = canonical([revision, sorted(actual.values())])
    if hashlib.sha256(identity.encode()).hexdigest() != manifest.get("dataset_id"):
        raise ValueError("holdout_identity_mismatch")


def _groups(rows):
    groups = {(r["suite"], r["system"], r["root_cause_service"], r["fault"]) for r in rows}
    if len(groups) != len(rows):
        raise ValueError("duplicate_split_group")
    return groups


def _overlaps(a, b):
    return (
        a["system"] == b["system"]
        and a["time_start"] <= b["time_end"]
        and b["time_start"] <= a["time_end"]
    )


def audit_frames(manifest: dict, development: pd.DataFrame, heldout: pd.DataFrame) -> dict:
    """Reject incomplete, overlapping or unbalanced splits without printing labels."""
    dev = _checked_rows(development, 3)
    test = _checked_rows(heldout, 2)
    _verify_binding(manifest, test)
    dev_groups, test_groups = _groups(dev), _groups(test)
    source_overlap = len({r["case"] for r in dev} & {r["case"] for r in test})
    group_overlap = len(dev_groups & test_groups)
    window_overlap = sum(_overlaps(a, b) for a, b in product(dev, test))
    internal_overlap = sum(_overlaps(a, b) for a, b in combinations(test, 2))
    # The original development label table has no content fingerprints. A
    # missing measurement must remain distinguishable from a verified zero.
    content_overlap = None
    if "content_sha256" in development.columns:
        dev_contents = {r["content_sha256"] for r in dev}
        if len(dev_contents) != len(dev):
            raise ValueError("duplicate_development_content")
        content_overlap = len(dev_contents & {r["content_sha256"] for r in test})
    if any((source_overlap, group_overlap, window_overlap, internal_overlap, content_overlap)):
        raise ValueError("split_overlap")
    return {
        "passed": True,
        "development_n": len(dev),
        "heldout_n": len(test),
        "development_groups": len(dev_groups),
        "heldout_groups": len(test_groups),
        "source_case_overlap": source_overlap,
        "group_overlap": group_overlap,
        "window_overlap": window_overlap,
        "heldout_window_overlap": internal_overlap,
        "content_overlap": content_overlap,
        "content_overlap_checked": content_overlap is not None,
        "content_binding_passed": True,
        "strata_passed": True,
        "strata_count": len(_STRATA),
    }
