import json
from types import SimpleNamespace

import pytest

from app.evaluation.observed_context import observe_context

pd = pytest.importorskip("pandas")


def view(columns, *, services=("a",), times=None, incident=10):
    n = len(next(iter(columns.values())))
    frame = pd.DataFrame({"time": range(n) if times is None else times, **columns})
    return SimpleNamespace(
        m=frame,
        services=services,
        incident=incident,
        start=int(frame.time.min()),
        end=int(frame.time.max()),
    )


def step(before, after):
    return [before] * 10 + [after] * 10


def test_peer_is_leave_one_out_and_service_names_are_literal():
    case = view(
        {
            "cart-api_mem": step(20, 80),
            "cart_mem": step(100, 100),
            "queue_mem": step(30, 60),
            "cart-api_socket": step(4, 16),
            "queue_workload": step(12, 6),
            "out-of-scope_mem": step(1, 100000),
        },
        services=("cart-api", "cart", "queue", "trace-only"),
    )
    original = case.m.copy()
    result = observe_context(case)
    assert set(result) == set(case.services)
    assert result["trace-only"] == {}
    assert result["cart-api"]["mem"] == {
        "fold": 4,
        "dir": 1,
        "pct": 100,
        "on": 0,
        "peer": 2.667,
        "new": False,
        "back": False,
    }
    assert result["cart-api"]["socket"]["peer"] is None
    assert "workload" not in result["cart-api"]
    assert result["queue"]["workload"]["dir"] == -1
    pd.testing.assert_frame_equal(original, case.m)


def test_latency_tail_and_new_errors_are_observations_not_packet_loss():
    case = view(
        {
            "a_latency-50": step(2, 2),
            "a_latency-90": step(3, 30),
            "a_error": step(0, 2),
            "a_tcp_retransmits": step(1, 20),
            "a_diskio": step(0, 0),
        }
    )
    a = observe_context(case)["a"]
    assert set(a) == {"p50", "p90", "error", "disk"}
    assert a["p50"]["dir"] == 0 and a["p90"]["fold"] == 10
    assert a["error"]["new"] and a["error"]["fold"] is None
    assert a["disk"]["fold"] is None and not a["disk"]["new"]
    case.m["a_packet_loss"] = step(3, 0)
    loss = observe_context(case)["a"]["loss"]
    assert loss["dir"] == -1 and loss["fold"] == 0


def test_isolated_spike_and_normal_variation_do_not_create_an_onset():
    a = observe_context(
        view(
            {
                "a_cpu": [10] * 12 + [10000] + [10] * 7,
                "a_socket": step(100, 101),
                "a_diskio": [10, 30] * 5 + [30] * 10,
                "a_error": [0] * 12 + [2] * 3 + [0] * 5,
            }
        )
    )["a"]
    for family in ("cpu", "socket", "disk"):
        assert a[family]["pct"] == 0 and a[family]["on"] is None
    assert a["error"]["on"] == 2 and a["error"]["pct"] == 30 and a["error"]["back"]


def test_missing_bins_never_join_spikes_or_fabricate_a_baseline():
    na = float("nan")
    case = view(
        {
            "a_socket": [na] * 10 + [100] * 10,
            "a_mem": [1] * 11 + [2, na, 2] + [1] * 6,
            "a_cpu": [1] * 10 + [float("inf")] * 10,
            "a_error": ["bad"] * 20,
            "a_diskio": [10] * 10 + [50] * 9 + [na],
            "a_latency-90": [1] * 9 + [na] + [4] * 10,
        }
    )
    a = observe_context(case)["a"]
    assert set(a) == {"mem", "disk", "p90"}
    assert a["mem"]["dir"] == 0
    assert a["disk"]["back"] is None and a["disk"]["pct"] == 90
    assert a["p90"]["on"] is None
    json.dumps(a, allow_nan=False)


def test_re2_bins_use_only_visible_window_and_ignore_duplicate_times():
    # Fifteen repeated samples count as one time bin. The isolated excursions
    # outside the five-minute window must never be used as a local reference.
    times = list(range(-700, 701)) + [15] * 30
    values = [1000 if t < -300 or t >= 300 else 30 if 30 <= t < 180 else 10 for t in times]
    values[-30:] = [2000] * 30
    case = view({"a_latency-90": values}, times=times, incident=0)
    case.m = case.m.sample(frac=1, random_state=10)
    signal = observe_context(case)["a"]["p90"]
    assert signal["dir"] == 1 and signal["on"] == 30
    assert signal["pct"] == 50 and signal["back"]

    case.end = 29
    assert observe_context(case)["a"]["p90"]["dir"] == 0


def test_insufficient_coverage_and_unknown_metrics_produce_empty_context():
    assert observe_context(view({"a_cpu": [1] * 13})) == {"a": {}}
    assert observe_context(view({"a_mem_hint": step(10, 20)})) == {"a": {}}
