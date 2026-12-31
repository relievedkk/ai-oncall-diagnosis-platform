"""Exercise recovery and candidate selection from synthetic, unlabeled observations."""

import pytest

from app.agent.aiops.single_pass import SinglePassChoice, validate_choice
from app.evaluation.single_pass_hypotheses import (
    collect_evidence,
    localization_support_refs,
    rank_hypotheses,
    supported_service,
)
from app.evaluation.single_pass_packet import build_packet
from tests.single_pass_helpers import view_of


def step(before, after):
    return [before] * 10 + [after] * 20


def choose(evidence, service, fault):
    packet = build_packet(evidence, rank_hypotheses(evidence))
    alias = next(key for key, name in packet.service_aliases if name == service)
    hypothesis = next(
        h for h in packet.payload["hypotheses"] if h["service"] == alias and h["fault"] == fault
    )
    return validate_choice(
        packet, SinglePassChoice(hypothesis_id=hypothesis["id"], decision="candidate")
    )


@pytest.mark.parametrize("rising_errors", [False, True])
def test_latency_recovery_is_not_a_delay_mechanism_even_during_other_errors(rising_errors):
    columns = {
        "a_" + name: step(10, 10)
        for name in ("workload", "cpu", "mem", "disk", "socket", "packet_loss")
    }
    columns["a_latency"] = step(100, 10)
    if rising_errors:
        columns["a_error"] = step(1, 5)
    e = collect_evidence(view_of(columns))
    delay = next(h for h in rank_hypotheses(e, limit=6) if h.fault == "delay")
    assert not delay.eligible and not delay.supporting_refs and not delay.candidate_supported
    columns["a_latency"] = step(10, 100)
    assert choose(collect_evidence(view_of(columns)), "a", "delay")["confirmed"]


@pytest.mark.parametrize("metric", ["latency", "failure_rate"])
def test_recovery_cannot_localize_or_confirm_a_cpu_shift(metric):
    columns = {"a_cpu": step(10, 30), "a_workload": step(10, 10), "a_" + metric: step(10, 1)}
    semantics = {"a_cpu": {"kind": "gauge", "unit": "percent"}}
    e = collect_evidence(view_of(columns), semantics=semantics)
    assert not localization_support_refs(e, "a")
    assert not supported_service(e, "a")
    result = choose(e, "a", "cpu")
    assert not result["confirmed"] and result["service"] is None
    assert "missing_independent_response_contrast" in result["downgrade_reasons"]
    columns["a_" + metric] = step(1, 10)
    assert choose(collect_evidence(view_of(columns), semantics=semantics), "a", "cpu")["confirmed"]


@pytest.mark.parametrize(("before", "confirmed"), [(210, False), (30, True)])
def test_socket_limit_needs_rising_usage_even_if_capacity_metadata_is_stale(before, confirmed):
    view = view_of(
        {"a_socket": step(before, 95), "a_latency": step(1, 5), "a_workload": step(1, 1)},
        logs=[(11, "a", "connection reset"), (17, "a", "connection reset")],
    )
    e = collect_evidence(
        view, semantics={"a_socket": {"kind": "gauge", "unit": "count", "resource_limit": 100}}
    )
    assert choose(e, "a", "socket")["confirmed"] is confirmed


def test_retain_one_independently_localized_service_among_isolated_cpu_spikes():
    columns = {s + "_cpu": step(1, 1000) for s in "abc"}
    columns.update(z_cpu=step(10, 30), z_latency=step(10, 60), z_workload=step(10, 10))
    e = collect_evidence(view_of(columns))
    assert [h.service for h in rank_hypotheses(e, limit=30)[:3]] == list("abc")
    assert [h.service for h in rank_hypotheses(e)[:3]] == list("abz")
    assert [h.service for h in rank_hypotheses(e, limit=2)] == list("ab")
    result = choose(e, "z", "cpu")
    assert result["candidate_service"] == "z" and not result["confirmed"]

    # Retain the original order when a top-three service already has independent evidence.
    columns.update(a_latency=step(10, 60), a_workload=step(10, 10))
    e = collect_evidence(view_of(columns))
    assert [h.service for h in rank_hypotheses(e)[:3]] == list("abc")
    assert {h.service for h in rank_hypotheses(e)} == set("abc")
