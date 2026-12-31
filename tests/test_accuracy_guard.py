from app.evaluation.accuracy_guard import build_guard_report, wilson_interval


def test_wilson_interval_is_bounded_and_contains_point_estimate():
    low, high = wilson_interval(34, 36)
    assert 0 <= low <= 34 / 36 <= high <= 1


def test_guard_rejects_unchecked_content_overlap_even_with_high_point_estimates():
    report = {
        "n": 36,
        "isolation": {"passed": True, "content_overlap_checked": False, "content_overlap": None},
        "after": {
            "proposal": {
                "service": {"n": 36, "d": 36},
                "mechanism": {"n": 36, "d": 36},
                "joint": {"n": 36, "d": 36},
            }
        },
        "execution": {"after": {"success": 36, "total": 36}},
    }
    guarded = build_guard_report(report)
    assert guarded["production_eligible"] is False
    assert "isolation_incomplete" in guarded["reasons"]


def test_guard_exposes_confidence_lower_bound():
    report = {
        "n": 36,
        "isolation": {"passed": True, "content_overlap_checked": True, "content_overlap": 0},
        "after": {
            "proposal": {
                "service": {"n": 34, "d": 36},
                "mechanism": {"n": 34, "d": 36},
                "joint": {"n": 33, "d": 36},
            }
        },
        "execution": {"after": {"success": 36, "total": 36}},
    }
    guarded = build_guard_report(report)
    assert guarded["metrics"]["mechanism"]["rate"] > 0.9
    assert guarded["metrics"]["mechanism"]["meets_lower_bound"] is False
    assert guarded["production_eligible"] is False
