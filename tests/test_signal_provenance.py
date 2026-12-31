"""A result may be read, but replay and incomplete data must never authorize work."""

import json

import pytest
from test_remediation_evidence_authority import observations
from test_remediation_service import build_service, restart_intent

from app.core.evidence import (
    decode_evidence_result,
    is_demo_source,
    successful_observation,
    valid_evidence,
)
from app.services.diagnosis_runner import _remediation_evidence

STAMP = "2026-12-27T00:01:00Z"


def item_for(kind):
    examples = {
        "metric": {"data_points": [{"timestamp": STAMP, "value": 1}], "latest": 1},
        "log": {"records": [{"LogJson": json.dumps({"message": "HTTP 503", "service": "orders"})}]},
        "alert": {"alerts": [{"labels": {"job": "orders"}, "state": "firing"}]},
    }
    return {
        "evidence_type": kind,
        "source": "configured-monitor",
        "payload": {"success": True, **examples[kind]},
    }


@pytest.mark.parametrize("kind", ["metric", "log", "alert"])
@pytest.mark.parametrize(
    "problem",
    [
        "report",
        "environment",
        "wrapper",
        "unknown",
        "stale",
        "row",
        "scope",
        "provenance",
        "limit",
    ],
)
def test_replay_and_incomplete_inputs_never_count_in_shared_evidence_gates(kind, problem):
    item = item_for(kind)
    assert valid_evidence(item)
    result = item["payload"]
    row = result[{"metric": "data_points", "alert": "alerts", "log": "records"}[kind]][0]
    if problem == "report":
        result["production_eligible"] = False
    elif problem == "environment":
        if kind == "alert":
            row["labels"]["environment"] = "public-replay"
        elif kind == "metric":
            row["environment"] = "public-replay"
        else:
            row["LogJson"] = json.dumps({"message": "HTTP 503", "environment": "public-replay"})
    elif problem == "wrapper":
        item["truncated"] = True
    elif problem == "unknown":
        result["data_status"] = "unknown"
    elif problem == "stale":
        result["data_status"] = " STALE "
    elif problem == "row":
        row["is_demo"] = " TRUE "
    elif problem == "scope":
        item["scope"] = "public"
    elif problem == "provenance":
        result["provenance"] = {"scope": "public", "production_eligible": False}
    elif problem == "limit":
        result["possibly_truncated"] = True
    assert not valid_evidence(item)
    assert not _remediation_evidence({"evidence": [item]})[0]["success"]


@pytest.mark.parametrize("kind", ["metric", "log", "alert"])
def test_regular_service_can_mention_public_data_in_free_text(kind):
    item = item_for(kind)
    item["service_name"] = "public-replay"
    item["payload"].update(data_status="available", truncated=False, possibly_truncated=False)
    item["payload"]["message"] = "environment=public-replay, production_eligible=false"
    item["payload"]["provenance"] = {"scope": "enterprise", "production_eligible": True}
    assert valid_evidence(item)
    assert _remediation_evidence({"evidence": [item]})[0]["success"]


@pytest.mark.parametrize("latest", [0, None, True, "nan", 10**500, []])
def test_inconsistent_latest_value_cannot_authorize_a_metric(latest):
    item = item_for("metric")
    item["payload"]["latest"] = latest
    assert not valid_evidence(item)


def test_typed_nested_provenance_is_bounded_and_unreadable_json_fails_closed():
    value = {}
    value["provenance"] = value
    assert is_demo_source(value)
    deep = "[" * 2000 + "0" + "]" * 2000
    assert decode_evidence_result(deep) is None
    assert not successful_observation("log", {"success": True, "records": [{"LogJson": deep}]})
    item = item_for("metric")
    item["payload"] = {
        "type": "text",
        "metadata": {"production_eligible": "false"},
        "text": json.dumps(item["payload"]),
    }
    assert decode_evidence_result(item)["is_demo"] is True
    assert not valid_evidence(item)


@pytest.mark.parametrize("case", ["point", "alert", "report", "limited", "unknown", "outer"])
@pytest.mark.asyncio
async def test_public_observations_do_not_enqueue_restart(tmp_path, case):
    service, repository = build_service(tmp_path)
    items = observations()
    alert, metric = items
    if case == "point":
        metric["payload"]["data_points"][0]["labels"] = {"environment": "public-replay"}
    elif case == "alert":
        alert["payload"]["alerts"][0]["labels"]["scope"] = "public"
    elif case == "report":
        metric["payload"]["production_eligible"] = False
    elif case == "limited":
        metric["payload"]["possibly_truncated"] = True
    elif case == "unknown":
        metric["payload"]["data_status"] = "unknown"
    else:
        metric["truncated"] = True
    action = await service.propose("diagnosis-public", restart_intent(), items)
    assert action["status"] == "denied"
    assert action["policy_reason"] == "missing_evidence"
    assert not repository.outbox_events
