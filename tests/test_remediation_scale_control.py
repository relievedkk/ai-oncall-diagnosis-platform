"""Exercise the real adapter and worker with a closed, in-process HTTP transport."""

import json
from datetime import UTC, datetime, timedelta
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest
from test_remediation_api import _client, _principal
from test_remediation_evidence_authority import observations, scale_intent
from test_remediation_service import restart_intent

from app.api import remediation as remediation_api
from app.api.remediation import _response
from app.config import config
from app.core.remediation_evidence import scale_report_matches
from app.harness.gateway import validate_remediation_adapter
from app.harness.scale_control import LIVE_ADAPTER, control_token
from app.repositories.diagnosis import InMemoryDiagnosisRepository
from app.repositories.remediation import InMemoryRemediationRepository
from app.services.auth_service import auth_service
from app.services.diagnosis_runner import DiagnosisRunner, _remediation_evidence
from app.services.remediation_service import RemediationConflict, RemediationService
from app.services.service_catalog import ServiceCatalog
from app.tasks.remediation import execute_remediation

pytestmark = pytest.mark.asyncio


class Control:
    scenario = "ok"
    state = None
    count = "3"

    def __init__(self, secret):
        self.secret = secret
        self.calls = []
        self.writes = []

    def handle(self, request):
        self.calls.append(request)
        if request.url.host == "metrics.invalid":
            assert request.method == "GET"
            assert "Authorization" not in request.headers
            assert request.url.params["query"] == 'oncall_desired_replicas{service="orders"}'
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {
                        "resultType": "vector",
                        "result": [
                            {
                                "metric": {"service": "orders"},
                                "value": [datetime.now(UTC).timestamp(), self.count],
                            }
                        ],
                    },
                },
            )
        assert request.url.host == "control.invalid"
        assert request.headers["Authorization"] == f"Bearer {self.secret}"
        if request.method == "GET":
            assert request.url.path == "/v1/services/orders/scale"
            if self.scenario == "redirect":
                return httpx.Response(307, headers={"Location": "https://elsewhere.invalid"})
            if self.state is None:
                return httpx.Response(
                    200,
                    json={
                        "service": "orders",
                        "revision": "a",
                        "desired_replicas": 4 if self.scenario == "drift" else 3,
                        "available_replicas": 3,
                        "last_change": None,
                        "settled": True,
                        "guards_passed": True,
                    },
                )
            if self.scenario == "external_change" and len(self.calls) >= 5:
                self.state.update(revision="foreign", last_change="another-operation")
            if self.scenario == "unknown":
                raise httpx.ReadTimeout(self.secret)
            return httpx.Response(200, json=self.state)

        self.writes.append(request)
        data = json.loads(request.content)
        rollback = request.url.path == "/v1/services/orders/rollback"
        if self.scenario == "rejected" or (rollback and self.scenario == "rollback_failed"):
            return httpx.Response(412, text=self.secret)
        guards = rollback or self.scenario not in {
            "rollback",
            "rollback_failed",
            "external_change",
            "rollback_lost_ack",
        }
        self.state = {
            "service": "orders",
            "revision": "c" if rollback else "b",
            "last_change": request.headers["Idempotency-Key"],
            "desired_replicas": 3 if rollback else 4,
            "available_replicas": 3 if rollback else 4,
            "guards_passed": guards,
            "settled": True,
        }
        if self.scenario == "lost_ack" or (rollback and self.scenario == "rollback_lost_ack"):
            raise httpx.ReadTimeout(self.secret)
        return httpx.Response(200, json={"accepted": True, "action_id": data["action_id"]})


@pytest.fixture
async def isolated(tmp_path, monkeypatch):
    secret = tmp_path / "control-token"
    secret.write_text("mock-control-credential-" + "x" * 24, encoding="ascii")
    monkeypatch.setattr(config, "remediation_adapter", LIVE_ADAPTER)
    monkeypatch.setattr(config, "remediation_mode", "assisted")
    monkeypatch.setattr(config, "remediation_control_origin", "https://control.invalid")
    monkeypatch.setattr(config, "prometheus_base_url", "https://metrics.invalid")
    monkeypatch.setattr(config, "remediation_control_token_file", str(secret))
    control = Control(control_token())
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(control.handle)),
    )
    path = tmp_path / "catalog.json"
    path.write_text(
        json.dumps(
            {
                "services": {
                    "orders": {
                        "remediation": {
                            "enabled": True,
                            "stateless": True,
                            "scale_https": True,
                            "allowed_modes": ["assisted"],
                            "allowed_actions": ["scale_out", "restart_instance"],
                            "max_replicas": 4,
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    jobs = InMemoryDiagnosisRepository()
    await jobs.create_or_get_job(
        {
            "diagnosis_id": "diagnosis",
            "event_key": "test",
            "service": "orders",
            "status": "queued",
        }
    )
    await jobs.claim_job("diagnosis", "task", "worker", execution_token="test-lease")
    await jobs.record_event(
        "diagnosis",
        {
            "type": "report",
            "report": "capacity",
            "diagnosis_result": {
                "outcome": "diagnosed",
                "root_cause_service": "orders",
                "diagnosis_complete": True,
                "cause_evidence_refs": ["metric-1"],
                "validation_issues": [],
            },
        },
        execution_token="test-lease",
    )
    repo = InMemoryRemediationRepository(jobs)
    repo.control_authorized = AsyncMock(return_value=True)
    return RemediationService(repository=repo, catalog=ServiceCatalog(str(path))), control


async def propose(service):
    evidence = observations(now=datetime.now(UTC))
    evidence[1]["evidence_ref"] = "metric-1"
    return await service.propose(
        "diagnosis", scale_intent(), evidence, execution_token="test-lease"
    )


async def approved(service):
    item = await propose(service)
    assert item["status"] == "awaiting_approval"
    assert not service.repository.outbox_events
    return await service.decide(item["id"], "approve", "7", confirm_service="orders")


@pytest.mark.parametrize(
    ("scenario", "status", "writes", "circuit"),
    [
        ("ok", "succeeded", 1, False),
        ("lost_ack", "succeeded", 1, False),
        ("rejected", "failed", 1, False),
        ("drift", "failed", 0, False),
        ("redirect", "failed", 0, False),
        ("unknown", "failed", 1, True),
        ("rollback", "rolled_back", 2, False),
        ("rollback_lost_ack", "rolled_back", 2, False),
        ("rollback_failed", "failed", 2, True),
        ("external_change", "failed", 1, True),
    ],
)
async def test_approved_scale_end_to_end(isolated, scenario, status, writes, circuit):
    service, control = isolated
    control.scenario = scenario
    item = await approved(service)
    key = item["id"]
    assert _response(item).baseline_replicas == 3
    assert await execute_remediation(key, "worker", service=service) == status
    assert await execute_remediation(key, "other", service=service) == "ignored"
    final = await service.get_action(key)
    assert await service.repository.is_circuit_open("orders") is circuit
    assert len(control.writes) == writes
    assert len(service.repository.outbox_events) == 1
    assert not any(request.url.host == "elsewhere.invalid" for request in control.calls)
    assert control.secret not in str(final)
    assert "control.invalid" not in str(final)
    assert "scale_profile" not in _response(final).model_dump_json()
    if writes:
        request = control.writes[0]
        assert request.headers["Idempotency-Key"] == key
        assert request.headers["If-Match"] == '"a"'
        assert json.loads(request.content) == {
            "expected_replicas": 3,
            "desired_replicas": 4,
            "action_id": key,
            "expires_at": item["approval_expires_at"].isoformat(),
        }
        assert final["prepared_payload"]["pre_change_snapshot"]["revision"] == "a"
    if writes == 2:
        request = control.writes[-1]
        assert request.headers["Idempotency-Key"] == key + "-rollback"
        assert request.headers["If-Match"] == '"b"'
        assert json.loads(request.content) == {
            "expected_replicas": 4,
            "desired_replicas": 3,
            "action_id": key,
        }
        assert final["verification_payload"]["success"] is False


async def test_live_approval_confirmation_and_deduplication(isolated):
    service, control = isolated
    item = await propose(service)
    another = await service.propose(
        "diagnosis",
        scale_intent().model_copy(update={"reason": "a second reason"}),
        observations(now=datetime.now(UTC)),
    )
    assert item["id"] == another["id"]
    for actor, target in (("7", None), ("7", "another"), ("agent", "orders"), ("0", "orders")):
        with pytest.raises(RemediationConflict):
            await service.decide(item["id"], "approve", actor, confirm_service=target)
    service.repository.control_authorized.return_value = False
    with pytest.raises(RemediationConflict):
        await service.decide(item["id"], "approve", "7", confirm_service="orders")
    assert (await service.decide(item["id"], "reject", "7"))["status"] == "rejected"
    assert await execute_remediation(item["id"], "other", service=service) == "ignored"
    assert all(r.url.host == "metrics.invalid" for r in control.calls)
    assert not service.repository.outbox_events


async def test_api_approval_requires_session_csrf_and_service_name(isolated, monkeypatch):
    service, control = isolated
    item = await propose(service)
    monkeypatch.setattr(remediation_api, "remediation_service", service)
    monkeypatch.setattr(auth_service, "get_principal", AsyncMock(return_value=_principal()))
    with _client(monkeypatch) as client:
        client.cookies.set(config.session_cookie_name, "session-value")
        client.cookies.set(config.csrf_cookie_name, "csrf-value")
        path = f"/api/remediations/{item['id']}/decision"
        headers = {"X-CSRF-Token": "csrf-value"}
        full = {"decision": "approve", "confirm_service": "orders"}
        assert client.post(path, json=full).status_code == 403
        assert client.post(path, headers=headers, json={"decision": "approve"}).status_code == 409
        result = client.post(path, headers=headers, json=full)
        assert result.status_code == 200
        assert result.json()["approved_by"] == "7"
        assert result.json()["adapter"] == "scale_https"
        assert client.post(path, headers=headers, json=full).status_code == 409
        assert len(service.repository.outbox_events) == 1
        assert not control.writes


async def test_old_dry_run_approval_can_never_become_live(isolated, monkeypatch):
    service, control = isolated
    with monkeypatch.context() as patch:
        patch.setattr(config, "remediation_adapter", "dry_run")
        item = await service.propose(
            "old", scale_intent(), observations(now=datetime.now(UTC), count=3)
        )
        await service.decide(item["id"], "approve", "7")
    assert await execute_remediation(item["id"], "worker", service=service) == "failed"
    assert not control.calls


@pytest.mark.parametrize("stage", ["approval", "execution", "before_post"])
@pytest.mark.parametrize("change", ["attempt", "report", "incomplete", "unbound"])
async def test_live_proposal_stays_bound_to_original_attempt_and_report(isolated, stage, change):
    service, control = isolated
    item = await propose(service)
    key = item["id"]
    repo = service.repository
    job = repo._diagnosis_repository._jobs["diagnosis"]
    grant = repo._actions[key]["evidence_snapshot"][0]
    assert grant["diagnosis_attempt"] == 1
    assert "report_sha256" not in _response(item).model_dump_json()

    def change_source():
        if change == "attempt":
            job["attempt_count"] += 1
        if change == "report":
            job["diagnosis_result"]["summary"] = "new conclusion"
        if change == "incomplete":
            job["diagnosis_result"].update(
                outcome="insufficient_evidence", diagnosis_complete=False
            )
        if change == "unbound":
            grant.pop("report_sha256", None)

    async def authorize(diagnosis_id, service_name, principal, binding, **kwargs):
        return scale_report_matches(
            diagnosis_id, service_name, job["attempt_count"], job["diagnosis_result"], binding
        )

    repo.control_authorized.side_effect = authorize
    if stage == "approval":
        change_source()
        with pytest.raises(RemediationConflict):
            await service.decide(key, "approve", "7", confirm_service="orders")
        assert not repo.outbox_events
    else:
        await service.decide(key, "approve", "7", confirm_service="orders")
        if stage == "before_post":
            original = service.apply_gateway_event

            async def update(*args, **kwargs):
                result = await original(*args, **kwargs)
                if result["status"] == "executing":
                    change_source()
                return result

            service.apply_gateway_event = update
        else:
            change_source()
        assert await execute_remediation(key, "worker", service=service) == "failed"
    assert not control.writes


async def test_live_metric_must_be_cited_by_this_task_and_actual_report(isolated):
    service, control = isolated
    observation = observations(now=datetime.now(UTC))[1]
    payload = {
        "task_scope": "aiops:diagnosis",
        "evidence_ref": "metric-1",
        "success": True,
        "result": observation["payload"],
    }
    row = {**observation, "payload": payload}
    evidence = _remediation_evidence(
        {
            "diagnosis_id": "diagnosis",
            "diagnosis_result": {"cause_evidence_refs": ["metric-1"]},
            "evidence": [
                {**row, "payload": {**payload, "evidence_ref": "metric-2"}},
                {**row, "payload": {**payload, "task_scope": "aiops:other"}},
                row,
            ],
        },
        cited_only=True,
    )
    assert len(evidence) == 1 and evidence[0]["evidence_ref"] == "metric-1"
    evidence[0]["evidence_ref"] = "metric-2"
    with pytest.raises(ValueError, match="cited metric"):
        await service.propose("diagnosis", scale_intent(), evidence, execution_token="test-lease")
    assert not service.repository.outbox_events and not control.writes


async def test_diagnosis_runner_passes_only_bound_live_metrics(isolated):
    service, control = isolated
    jobs = service.repository._diagnosis_repository
    tool_item = {
        "source": "query_service_metric",
        "task_scope": "aiops:diagnosis",
        "evidence_type": "metric",
        "success": True,
        "result": json.dumps(observations(now=datetime.now(UTC))[1]["payload"]),
    }
    await jobs.record_event(
        "diagnosis",
        {
            "type": "step_complete",
            "stage": "step_executed",
            "current_step": "check capacity",
            "tool_evidence": [
                {**tool_item, "evidence_ref": "unrelated"},
                {**tool_item, "evidence_ref": "metric-1"},
            ],
        },
        execution_token="test-lease",
    )
    runner = DiagnosisRunner(jobs, remediation=service)
    await runner._submit_remediation(
        "diagnosis", {"remediation": scale_intent().model_dump(mode="json")}, "test-lease"
    )
    (proposal,) = await service.repository.list()
    assert proposal["status"] == "awaiting_approval"
    baseline, metric = proposal["evidence_snapshot"]
    assert baseline["diagnosis_attempt"] == 1
    assert metric["evidence_ref"] == "metric-1"
    assert not control.writes


@pytest.mark.parametrize("change", ["owner", "catalog", "origin", "adapter", "expiry", "approval"])
async def test_revalidate_before_execution(isolated, monkeypatch, change):
    service, control = isolated
    item = await approved(service)
    if change == "owner":
        service.repository.control_authorized.return_value = False
    if change == "catalog":
        service.catalog.path.write_text('{"services":{}}', encoding="utf-8")
    if change == "origin":
        monkeypatch.setattr(config, "remediation_control_origin", "https://changed.invalid")
    if change == "adapter":
        monkeypatch.setattr(config, "remediation_adapter", "dry_run")
    if change == "expiry":
        service.repository._actions[item["id"]]["approval_expires_at"] = datetime.now(
            UTC
        ) - timedelta(seconds=1)
    if change == "approval":
        service.repository._actions[item["id"]]["approved_by"] = None
    assert await execute_remediation(item["id"], "worker", service=service) == "failed"
    assert all(r.url.host == "metrics.invalid" for r in control.calls)


async def test_stale_prepared_grant_only_observes(isolated):
    service, control = isolated
    item = await approved(service)
    key = item["id"]
    service.repository._actions[key].update(
        status="executing",
        updated_at=datetime.now(UTC) - timedelta(hours=1),
        prepared_payload={
            "intent": item["intent_payload"],
            "pre_change_snapshot": {"revision": "a", "desired_replicas": 3},
            "verification_spec": {"kind": "scale_out", "target_replicas": 4},
            "rollback_token": key,
        },
    )
    control.state = {
        "service": "orders",
        "revision": "b",
        "desired_replicas": 4,
        "available_replicas": 4,
        "settled": True,
        "guards_passed": True,
        "last_change": key,
    }
    assert await execute_remediation(key, "new", service=service) == "succeeded"
    assert len(control.calls) == 2 and not control.writes


async def test_unsupported_action_and_capacity_fail_closed(isolated):
    service, control = isolated
    denied = await service.propose("other", restart_intent(), observations(now=datetime.now(UTC)))
    assert denied["status"] == "denied" and not control.calls
    control.count = "4"
    assert (await propose(service))["status"] == "denied"
    assert not service.repository.outbox_events and not control.writes


async def test_control_configuration_rejects_unsafe_origins_and_auto_mode(isolated, monkeypatch):
    validate_remediation_adapter()
    with monkeypatch.context() as patch:
        patch.setattr(config, "remediation_mode", "guarded_auto")
        with pytest.raises(RuntimeError):
            validate_remediation_adapter()
    for origin in (
        "http://control.invalid",
        "https://control.invalid/path",
        "https://user@control.invalid",
        "https://control.invalid#frag",
        "https://control.invalid?next=other",
        "https://control.invalid:65536",
    ):
        monkeypatch.setattr(config, "remediation_control_origin", origin)
        with pytest.raises(RuntimeError):
            validate_remediation_adapter()
    monkeypatch.setattr(config, "remediation_control_token_file", "")
    with pytest.raises(ValueError):
        control_token()
