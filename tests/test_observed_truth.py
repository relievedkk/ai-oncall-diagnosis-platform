from __future__ import annotations

import hashlib

import pandas as pd
import pytest

from app.core.single_pass import FAULTS, canonical
from app.evaluation.observed_truth import audit_frames


def _frame(per_stratum: int, offset: int, with_content: bool = False) -> pd.DataFrame:
    rows = []
    number = 1
    for system in ("ob", "ss", "tt"):
        for fault in FAULTS:
            for service_number in range(per_stratum):
                rows.append(
                    {
                        "case_id": f"case-{number:03}",
                        "case": f"source-{offset}-{number}",
                        "suite": "RE2",
                        "system": system,
                        "root_cause_service": f"service-{offset}-{service_number}",
                        "fault": fault,
                        "time_start": offset + number * 10,
                        "time_end": offset + number * 10 + 1,
                    }
                )
                number += 1
    frame = pd.DataFrame(rows)
    if with_content:
        frame["content_sha256"] = [
            hashlib.sha256(f"content-{offset}-{i}".encode()).hexdigest() for i in range(len(frame))
        ]
    return frame


def _manifest(heldout: pd.DataFrame) -> dict:
    contents = dict(zip(heldout.case_id, heldout.content_sha256, strict=True))
    revision = "a" * 40
    return {
        "source_revision": revision,
        "cases": [{"case_id": case_id, "case": case_id} for case_id in heldout.case_id],
        "content_sha256": contents,
        "dataset_id": hashlib.sha256(
            canonical([revision, sorted(contents.values())]).encode()
        ).hexdigest(),
    }


def test_clean_split_passes_without_development_fingerprint() -> None:
    development = _frame(3, 0)
    heldout = _frame(2, 10_000, with_content=True)
    result = audit_frames(_manifest(heldout), development, heldout)
    assert result["passed"] is True
    assert result["development_n"] == 54
    assert result["heldout_n"] == 36
    assert result["content_overlap"] is None
    assert result["content_overlap_checked"] is False


def test_clean_split_checks_development_fingerprint() -> None:
    development = _frame(3, 0, with_content=True)
    heldout = _frame(2, 10_000, with_content=True)
    result = audit_frames(_manifest(heldout), development, heldout)
    assert result["content_overlap"] == 0
    assert result["content_overlap_checked"] is True


@pytest.mark.parametrize(
    "mutate, error",
    [
        (lambda d, h: h.drop(index=0), "invalid_split_scope"),
        (
            lambda d, h: h.assign(case_id=lambda x: x.case_id.mask(x.index == 0, "bad")),
            "invalid_split_aliases",
        ),
        (
            lambda d, h: h.assign(case=lambda x: x.case.mask(x.index == 0, d.case.iloc[0])),
            "split_overlap",
        ),
        (
            lambda d, h: h.assign(time_start=lambda x: x.time_start.mask(x.index == 0, -1)),
            "split_overlap",
        ),
        (
            lambda d, h: h.assign(
                content_sha256=lambda x: x.content_sha256.mask(x.index == 0, "bad")
            ),
            "invalid_content_digest",
        ),
    ],
)
def test_invalid_split_is_rejected(mutate, error: str) -> None:
    development = _frame(3, 0)
    heldout = _frame(2, 10_000, with_content=True)
    broken = mutate(development, heldout)
    with pytest.raises(ValueError, match=error):
        audit_frames(_manifest(broken), development, broken)


def test_manifest_binding_is_rejected_when_content_changes() -> None:
    development = _frame(3, 0)
    heldout = _frame(2, 10_000, with_content=True)
    manifest = _manifest(heldout)
    heldout.loc[0, "content_sha256"] = hashlib.sha256(b"tampered").hexdigest()
    with pytest.raises(ValueError, match="holdout_content_mismatch"):
        audit_frames(manifest, development, heldout)


def test_cross_split_group_and_window_overlap_is_rejected() -> None:
    development = _frame(3, 0)
    heldout = _frame(2, 10_000, with_content=True)
    heldout.loc[0, "root_cause_service"] = development.loc[0, "root_cause_service"]
    heldout.loc[0, "time_start"] = development.loc[0, "time_start"]
    heldout.loc[0, "time_end"] = development.loc[0, "time_end"]
    with pytest.raises(ValueError, match="split_overlap"):
        audit_frames(_manifest(heldout), development, heldout)
