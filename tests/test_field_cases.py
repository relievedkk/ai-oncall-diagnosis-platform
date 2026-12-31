"""A dedicated, migrated TEST_DATABASE_URL is required for durable review and CAS tests."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import field, operations, reviews
from app.config import config
from app.core.auth import ApiKeyMiddleware
from app.db.models import (
    AlertSilence,
    DiagnosisEvidence,
    DiagnosisJob as Job,
    DiagnosisReport,
    FieldBatch,
    FieldRun,
    OutboxEvent,
)
from app.repositories.diagnosis import SQLAlchemyDiagnosisRepository, retry_delivery_id
from app.services import organization
from app.services.auth_service import SessionPrincipal, auth_service
from app.services.incident_reviews import ReviewCommand, append_revision, capture


def command(attempt=1, version=0, publish=True):
    return {
        "attempt": attempt,
        "version": version,
        "publish": publish,
        "content": {
            "finding": "confirmed",
            "service": "orders",
            "fault_type": "pool",
            "impact": "private-impact",
            "cause": "case-sensitive",
            "resolution": "private-repair",
        },
    }


def example_metric(job):
    return DiagnosisEvidence(
        diagnosis_id=job.diagnosis_id,
        evidence_type="metric",
        attempt=1,
        source="isolated-test",
        payload={
            "success": True,
            "query": {"metric_name": "latency_p95", "service_name": job.service},
            "result": {
                "success": True,
                "data_status": "ok",
                "data_points": [{"timestamp": job.created_at.timestamp(), "value": 212}],
            },
        },
    )


@pytest.fixture
async def scope(monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("migrated TEST_DATABASE_URL required")
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    key = uuid4().hex[:12]
    source = "staging-" + key
    service = "web-" + key
    now = datetime.now(UTC)
    ids = [key + str(i) for i in range(5)]
    other = "production-" + key
    async with sessions.begin() as s:
        for i, ident in enumerate(ids):
            origin = source if i < 2 or i == 4 else other if i == 2 else None
            j = Job(
                diagnosis_id=ident,
                event_key=ident,
                service=service if i != 4 else "billing-" + key,
                status="completed" if i else "failed",
                created_at=now - timedelta(minutes=2),
                completed_at=now - timedelta(minutes=1),
                attempt_count=1,
                alert_payload={
                    "owner": "other",
                    "labels": {"instance": "private-host", "environment": "production"},
                },
                alert_name="Latency",
                alert_status="firing",
                severity="warning",
                trigger="alertmanager",
                ingest_source=origin,
                ingest_environment=origin.split("-")[0] if origin else None,
                ingest_revision="e" * 64 if origin else None,
            )
            s.add(j)
            await s.flush()
            if i == 2:
                s.add(example_metric(j))
            s.add(
                DiagnosisReport(
                    diagnosis_id=ident,
                    content="private-note",
                    structured_result={
                        "outcome": "diagnosed",
                        "root_cause_service": "orders",
                        "fault_type": "pool",
                        "diagnosis_complete": True,
                    },
                )
            )
            await s.flush()
            await append_revision(
                s,
                j,
                SimpleNamespace(user_id=1, display_name="original"),
                ReviewCommand(**command()),
            )

    async def get_principal(token):
        uid = {"author": 1, "admin": 2, "viewer": 3, "oncall": 4}.get(token)
        if not uid:
            return None
        role = "operator" if token in ("author", "oncall") else token
        return SessionPrincipal(
            uid, token, token, role, now + timedelta(hours=1), auth_service.hash_secret("csrf")
        )

    monkeypatch.setattr(auth_service, "get_principal", get_principal)
    for name, value in {
        "auth_enabled": True,
        "web_login_enabled": True,
        "api_key": "local-test",
        "team_isolation_enabled": True,
    }.items():
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(
        organization,
        "directory",
        lambda: SimpleNamespace(
            teams=[SimpleNamespace(members={"author", "oncall", "viewer"}, services={service})]
        ),
    )
    app = FastAPI()
    app.add_middleware(ApiKeyMiddleware)
    for router in (field, operations, reviews):
        monkeypatch.setattr(router, "database_manager", SimpleNamespace(session_factory=sessions))
        app.include_router(router.router, prefix="/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver/api/aiops/",
        cookies={config.session_cookie_name: "admin", config.csrf_cookie_name: "csrf"},
        headers={"X-CSRF-Token": "csrf"},
    ) as client:
        try:
            yield client, ids, source, service
        finally:
            async with sessions.begin() as s:
                await s.execute(
                    delete(FieldRun).where(
                        FieldRun.batch_id.in_(
                            select(FieldBatch.id).where(FieldBatch.source.in_((source, other)))
                        )
                    )
                )
                await s.execute(delete(FieldBatch).where(FieldBatch.source.in_((source, other))))
                await s.execute(delete(AlertSilence).where(AlertSilence.service == service))
                await s.execute(delete(Job).where(Job.diagnosis_id.in_(ids)))
            await engine.dispose()


def decision(key):
    return {
        "attempt": 1,
        "version": 0,
        "review_version": 1,
        "incident_key": key,
        "reason": "accepted",
    }


async def freeze(client, source, service):
    pool = await client.get("field", params={"source": source, "service": service})
    assert pool.status_code == 200, pool.text
    d = pool.json()
    body = {"source": source, "service": service, "digest": d["digest"], "days": 30}
    return await client.post("field/batches", json=body), body


@pytest.mark.integration
async def test_freeze_compare_replay_and_independent_review(scope):
    c, ids, source, service = scope
    path = f"jobs/{ids[0]}/adjudication"
    c.cookies.set(config.session_cookie_name, "author")
    assert (await c.get(path)).json()["contributed"]
    assert (await c.post(path, json=decision("INC-001"))).status_code == 403
    c.cookies.set(config.session_cookie_name, "viewer")
    assert (await c.post(path, json=decision("INC-001"))).status_code == 403
    c.cookies.set(config.session_cookie_name, "oncall")
    assert (await c.get(f"jobs/{ids[3]}/adjudication")).status_code == 404
    assert (await c.get(f"jobs/{ids[4]}/adjudication")).status_code == 404
    assert (await c.get("field/batches")).status_code == 403
    assert (
        await c.post(path, json=decision("INC-001"), headers={"X-CSRF-Token": "wrong"})
    ).status_code == 403
    results = await asyncio.gather(*(c.post(path, json=decision("INC-001")) for _ in range(2)))
    assert sorted(r.status_code for r in results) == [201, 409]
    assert (
        await c.post(f"jobs/{ids[1]}/adjudication", json=decision("INC-002"))
    ).status_code == 201
    pool = (await c.get("field", params={"source": source})).json()
    assert pool["counts"]["accepted"] == pool["total"] == 2
    assert pool["readiness"]["confirmed"] == 2 and not pool["readiness"]["production_confirmed"]
    c.cookies.set(config.session_cookie_name, "admin")
    resp, body = await freeze(c, source, service)
    assert resp.status_code == 200, resp.text
    assert resp.json()["created"]
    batch = "field/batches/" + resp.json()["id"]
    assert not (await c.post("field/batches", json=body)).json()["created"]
    data = (await c.get(batch)).json()
    assert data["summary"]["confirmed"] == 2 and data["summary"]["failed"] == 1
    assert data["summary"]["service_hit"]["n"] == 1
    assert data["summary"]["gate"]["state"] == "insufficient"
    assessment = (await c.get(batch + "/acceptance")).json()
    assert not assessment["ready"] and assessment["remaining"] == 30
    questions = await c.get(batch + "/files/questions")
    assert questions.headers["cache-control"] == "no-store"
    for raw in (
        "private",
        "case-sensitive",
        "orders",
        "pool",
        "INC-001",
        ids[0],
        "answer",
        "actual_",
    ):
        assert raw not in questions.text
    template = (await c.get(batch + "/files/template")).json()
    url = batch + "/runs/model-1"
    result = await c.post(url, json=template)
    assert result.status_code == 200, result.text
    assert result.json()["candidate"]["missing"] == 2
    assert (await c.get(url)).json() == result.json()
    assert (await c.post(url, json=template)).status_code == 200
    template["cases"][0].update(
        status="completed",
        complete=True,
        outcome="diagnosed",
        predicted_service="orders",
        predicted_fault="pool",
    )
    assert (await c.post(url, json=template)).status_code == 409
    assert (
        await c.post(url, content='{"a":0,"a":1}', headers={"Content-Type": "application/json"})
    ).status_code == 422
    assert (
        await c.post(url, content=b" " * 2097153, headers={"Content-Type": "application/json"})
    ).status_code == 413
    assert (await c.post(f"jobs/{ids[0]}/review", json=command(version=1))).status_code == 201
    assert (await c.get(batch + "/acceptance")).json()["stale"] == 1
    assert (await c.post("field/batches", json=body)).status_code == 409
    assert (await c.get(batch + "/files/questions")).text == questions.text
    c.cookies.set(config.session_cookie_name, "oncall")
    assert (await c.get(batch + "/files/answers")).status_code == 403
    assert (
        await c.get(batch + "/files/answers", headers={"X-API-Key": "local-test"})
    ).status_code == 403


@pytest.mark.integration
async def test_retries_capture_only_current_evidence_and_prediction(scope):
    _, ids, _, _ = scope
    job_id = ids[0]
    sessions = field.database_manager.session_factory
    repo = SQLAlchemyDiagnosisRepository(sessions)
    await repo.record_event(job_id, {"type": "log", "stage": "old"})
    async with sessions.begin() as session:
        job = await session.get(Job, job_id)
        job.status = "retrying"
    claim = await repo.claim_job(
        job_id, retry_delivery_id(job_id, 1), "local", execution_token="new"
    )
    assert claim == "claimed"
    await repo.record_event(
        job_id,
        {"type": "metric", "stage": "current", "tool_evidence": [{"evidence_type": "log"}]},
        execution_token="new",
    )
    async with sessions.begin() as session:
        snapshot = await capture(session, await session.get(Job, job_id))
        assert snapshot["attempt"] == 2 and not snapshot["prediction"]
        assert [item["kind"] for item in snapshot["observations"]] == ["metric", "log"]


@pytest.mark.integration
async def test_narrower_window_keeps_selected_origin(scope):
    c, ids, source, _ = scope
    async with field.database_manager.session_factory.begin() as session:
        for i in (0, 1, 4):
            job = await session.get(Job, ids[i])
            job.created_at = datetime.now(UTC) - timedelta(days=3)
    pool = (await c.get("field", params={"source": source, "days": 1})).json()
    assert pool["source"] == source and pool["environment"] == "staging"
    assert pool["total"] == 0 and pool["blocked"]
    assert (await c.get("field", params={"source": "production-unavailable"})).status_code == 404


@pytest.mark.integration
async def test_duplicate_case_blocks_and_version_is_not_reusable(scope):
    c, ids, source, service = scope
    for ident in ids[:2]:
        assert (
            await c.post(f"jobs/{ident}/adjudication", json=decision("INC-002"))
        ).status_code == 201
    assert (await freeze(c, source, service))[0].status_code == 409
    progress = (await c.get("field", params={"source": source})).json()["readiness"]
    assert progress["duplicate_rows"] == 2 and progress["confirmed"] == 0
    p = f"jobs/{ids[1]}/adjudication"
    assert (
        await c.post(
            p, json={"version": 1, "review_version": 1, "attempt": 1, "reason": "duplicate"}
        )
    ).status_code == 201
    assert (await freeze(c, source, service))[0].status_code == 200
    assert (
        await c.post(f"jobs/{ids[1]}/review", json=command(version=1, publish=False))
    ).status_code == 201
    assert (await c.get(p)).status_code == 409
    pool = (await c.get("field", params={"source": source, "service": service})).json()
    assert pool["counts"]["unpublished"] == 1


@pytest.mark.integration
async def test_silences_and_service_objectives_exclude_other_origins(scope):
    c, ids, source, service = scope
    for idx in (0, 2):
        assert (
            await c.post(
                f"jobs/{ids[idx]}/silence",
                json={"version": 0, "minutes": 30, "reason": "maintenance"},
            )
        ).status_code == 200
    report = (await c.get("incidents", params={"q": service, "view": "all"})).json()
    assert report["counts"]["muted"] == 2 and report["counts"]["active"] == 1
    assert len((await c.get(f"jobs/{ids[0]}/silence")).json()["items"]) == 1
    assert (await c.get("slo", params={"service": service})).json()["items"][0]["total"] == 2
    assert any(r["source"] == source for r in (await c.get("source-activity")).json()["items"])


@pytest.mark.integration
async def test_public_view_rejects_machine_and_team_and_has_no_effect_on_pool(scope):
    client, _, source, _ = scope
    path = "field/public/"
    current = (await client.get("field", params={"source": source})).json()
    report = await client.get(path + "report")
    assert report.status_code == 200 and report.headers["cache-control"] == "no-store"
    assert report.json()["production_eligible"] is False
    body = (await client.get(path + "template")).json()
    run = await client.post(path + "compare", json=body)
    assert run.json()["summary"]["missing"] == 34
    assert (
        await client.post(path + "compare", json=body, headers={"X-CSRF-Token": "bad"})
    ).status_code == 403
    assert (
        await client.post(
            path + "compare", content="x" * 262145, headers={"Content-Type": "application/json"}
        )
    ).status_code == 413
    assert (await client.get("field", params={"source": source})).json()["digest"] == current[
        "digest"
    ]
    assert (
        await client.get(path + "report", headers={"X-API-Key": "local-test"})
    ).status_code == 403
    client.cookies.set(config.session_cookie_name, "oncall")
    for uri in (
        path + "report",
        "sources/" + source + "/acceptance",
        "field/batches/some/acceptance",
    ):
        assert (await client.get(uri)).status_code == 403


@pytest.mark.integration
@pytest.mark.parametrize("observations", [True, False])
async def test_isolated_threshold_and_revoked_source(scope, monkeypatch, observations):
    # Synthetic database rows only. No external receiver or deployment credentials.
    client, ids, staging, service = scope
    name = staging.replace("staging-", "production-")
    route = SimpleNamespace(
        binding=SimpleNamespace(
            name=name, revision="e" * 64, environment="production", mappings={service: "f" * 64}
        ),
        issues=[],
        spec=SimpleNamespace(services=[service], mode="live", environment="production"),
        services=[{"name": service, "warnings": []}],
    )
    registry = {name: route}

    async def current():
        return registry

    monkeypatch.setattr(field, "load_registry", current)
    sessions = field.database_manager.session_factory
    async with sessions.begin() as session:
        source = await session.get(Job, ids[2])
        source.alert_payload = {"catalog_binding": "f" * 64}
        source.event_key = "source-" + uuid4().hex * 2
        for _ in range(29):
            ident = uuid4().hex
            ids.append(ident)
            job = Job(
                diagnosis_id=ident,
                event_key="source-" + ident * 2,
                service=service,
                status=source.status,
                created_at=source.created_at,
                completed_at=source.completed_at,
                attempt_count=1,
                alert_payload={"catalog_binding": "f" * 64},
                alert_name="Latency",
                alert_status="firing",
                severity="warning",
                trigger="alertmanager",
                ingest_source=name,
                ingest_environment="production",
                ingest_revision="e" * 64,
            )
            session.add(job)
            await session.flush()
            if observations:
                session.add(example_metric(job))
            session.add(
                DiagnosisReport(
                    diagnosis_id=ident,
                    content="local",
                    structured_result={
                        "outcome": "diagnosed",
                        "root_cause_service": "orders",
                        "fault_type": "pool",
                        "diagnosis_complete": True,
                    },
                )
            )
            await session.flush()
            await append_revision(
                session,
                job,
                SimpleNamespace(user_id=1, display_name="author"),
                ReviewCommand(**command()),
            )
    for i, key in enumerate([ids[2], *ids[5:]]):
        response = await client.post(f"jobs/{key}/adjudication", json=decision(f"LAB-{i:04}"))
        assert response.status_code == 201
        if i == 28:
            progress = (await client.get("field", params={"source": name})).json()["readiness"]
            assert progress["production_confirmed"] == 29 and progress["remaining"] == 1
    resp, _ = await freeze(client, name, service)
    batch = "field/batches/" + resp.json()["id"]
    acceptance = batch + "/acceptance"
    check = (await client.get(acceptance)).json()
    assert (
        check["production_confirmed"] == 30
        and check["ready"] is observations
        and check["remaining"] == 0
    )
    assert check["quality"]["gate"]["state"] == "pass"
    assert check["production_observed"] == (30 if observations else 1)
    assert (
        check["without_observations"] == check["observations_needed"] == (0 if observations else 29)
    )
    assert "LAB-" not in str(check)
    report = (await client.get(f"sources/{name}/acceptance")).json()
    assert report["services"][0]["jobs"] == 30 and not report["ready"]
    assert report["services"][0]["active"] == 30
    assert report["services"][0]["unbound"] == 0
    async with sessions.begin() as session:
        for job in await session.scalars(select(Job).where(Job.ingest_source == name)):
            job.alert_status = "resolved"
            job.resolved_at = job.completed_at
        session.add(
            OutboxEvent(
                diagnosis_id=ids[2],
                event_type="diagnosis.requested",
                task_name="test",
                queue_name="isolated",
                payload={},
                status="published",
                published_at=datetime.now(UTC),
                attempts=1,
            )
        )
    status = (await client.get(f"sources/{name}/acceptance")).json()
    assert status["services"][0]["verified"] == 1 and status["ready"]
    assert status["services"][0]["delivery_backlog"] == 0
    async with sessions.begin() as session:
        for kind, state in (
            ("diagnosis.retry", "pending"),
            ("diagnosis.recovered", "publishing"),
            ("remediation.requested", "pending"),
        ):
            session.add(
                OutboxEvent(
                    diagnosis_id=ids[2],
                    event_type=kind,
                    task_name="test",
                    queue_name="isolated",
                    payload={},
                    status=state,
                    attempts=1,
                )
            )
    for outside in (False, True):
        if outside:
            async with sessions.begin() as session:
                original = await session.get(Job, ids[2])
                created = original.created_at
                original.created_at = datetime.now(UTC) - timedelta(days=96)
                original.ingest_revision = "b" * 64
        status = (await client.get(f"sources/{name}/acceptance")).json()
        result = status["services"][0]
        assert not status["ready"] and result["delivery_backlog"] == 1
        assert result["jobs"] == (29 if outside else 30)
        assert result["verified"] == 0 and result["pending"] == 0
        assert any("发布确认" in reason for reason in result["reasons"])
    async with sessions.begin() as session:
        original = await session.get(Job, ids[2])
        original.created_at = created
        original.ingest_revision = route.binding.revision
        for message in await session.scalars(
            select(OutboxEvent).where(
                OutboxEvent.diagnosis_id == ids[2],
                OutboxEvent.event_type.in_(("diagnosis.retry", "diagnosis.recovered")),
            )
        ):
            message.status = "published"
            message.published_at = datetime.now(UTC)
    status = (await client.get(f"sources/{name}/acceptance")).json()
    assert status["ready"] and status["services"][0]["delivery_backlog"] == 0
    async with sessions.begin() as session:
        original = await session.get(Job, ids[2])
        original.alert_payload = {"catalog_binding": "b" * 64}
    status = (await client.get(f"sources/{name}/acceptance")).json()
    assert (
        status["services"][0]["unbound"] == 1
        and status["services"][0]["verified"] == 0
        and not status["ready"]
    )
    assert not (await client.get(acceptance)).json()["ready"]
    assert (await client.get(acceptance + "?release=unknown")).status_code == 404
    blank = (await client.get(batch + "/files/template")).json()
    assert (await client.post(batch + "/runs/empty", json=blank)).status_code == 200
    assert not (await client.get(acceptance + "?release=empty")).json()["ready"]
    route.binding.revision = "a" * 64
    changed = (await client.get(acceptance)).json()
    assert not changed["ready"] and changed["changed_revision"] == 30
    registry.clear()
    assert not (await client.get(acceptance)).json()["ready"]
    assert (await client.get(f"sources/{name}/acceptance")).status_code == 404
