"""Interleaved Alertmanager delivery, cross-instance recovery and rollback."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models import Base, DiagnosisJob, OutboxEvent, PendingAlertResolution
from app.evaluation.signal_replay import deliveries
from app.evaluation.signal_sources import frozen_history
from app.models.alerts import AlertmanagerWebhook, canonical_alert_timestamp
from app.repositories import diagnosis, pending_resolution as pending
from app.repositories.diagnosis import InMemoryDiagnosisRepository, SQLAlchemyDiagnosisRepository
from app.services.alert_diagnosis_service import AlertDiagnosisService
from app.services.business_sources import Binding


def notice(
    resolved=False,
    *,
    fingerprint="sample",
    name="checkout",
    region="east",
    starts="2026-09-01T00:00:00.123456001Z",
    end="2026-09-01T00:15:00Z",
):
    return AlertmanagerWebhook.model_validate(
        {
            "alerts": [
                {
                    "status": "resolved" if resolved else "firing",
                    "labels": {"service": name, "alertname": "Latency", "region": region},
                    "annotations": {"description": "private-message"},
                    "fingerprint": fingerprint,
                    "startsAt": starts,
                    "endsAt": end if resolved else "",
                }
            ]
        }
    )


def service(repo):
    return AlertDiagnosisService(repo, inline_worker=False)


async def reversed_history(writer, reader):
    # All recoveries arrive before all triggers, including recurring products.
    events = frozen_history()["incidents"]
    for event in events:
        for batch in deliveries(event, "resolved"):
            assert await writer.handle_webhook(batch) == []
            assert await reader.handle_webhook(batch) == []
    assert not await reader.repository.list_jobs()
    assert not await reader.repository.claim_outbox("no-phantoms", limit=100)
    expected = {}
    for event in events:
        for batch in deliveries(event, "firing", alternate_time=True):
            ids = await reader.handle_webhook(batch)
            assert len(ids) == len(batch.alerts)
            assert not set(ids).intersection(expected)
            for identifier in ids:
                expected[identifier] = event["end"]
        for recovery in deliveries(event, "resolved"):
            assert await reader.handle_webhook(recovery) == []
    for identifier, end in expected.items():
        job = await writer.repository.get_job(identifier)
        assert job["alert_status"] == "resolved"
        assert canonical_alert_timestamp(job["resolved_at"]) == end
        assert job["notification_count"] == 1
    outbox = await reader.repository.claim_outbox("isolated", limit=len(expected) + 1)
    assert len(outbox) == len(expected) == 93
    assert {row["diagnosis_id"] for row in outbox} == set(expected)


async def test_reversed_cloud_history_creates_no_phantom_incidents():
    repo = InMemoryDiagnosisRepository()
    await reversed_history(service(repo), service(repo))
    assert not repo._early


async def scoped_recovery(writer, reader):
    source = Binding("one", "production", "r1", {"checkout": "a", "orders": "b"})
    rotated = Binding("one", "production", "r2", {"checkout": "a", "orders": "b"})
    other = Binding("two", "production", "r1", {"checkout": "a"})
    staging = Binding("one", "staging", "r1", {"checkout": "a"})
    await writer.handle_webhook(notice(True), source=source)
    for scope, name in [
        (other, "checkout"),
        (None, "checkout"),
        (source, "orders"),
        (staging, "checkout"),
    ]:
        [identifier] = await reader.handle_webhook(notice(name=name), source=scope)
        assert (await writer.repository.get_job(identifier))["alert_status"] == "firing"
    [matched] = await reader.handle_webhook(
        notice(starts="2026-09-01T08:00:00.123456001+08:00"), source=rotated
    )
    assert (await writer.repository.get_job(matched))["alert_status"] == "resolved"


async def test_early_recovery_binds_to_source_environment_and_service():
    repo = InMemoryDiagnosisRepository()
    await scoped_recovery(service(repo), service(repo))


async def test_fingerprintless_early_recovery_requires_all_labels_and_nanoseconds():
    repo = InMemoryDiagnosisRepository()
    api = service(repo)
    await api.handle_webhook(notice(True, fingerprint=""))
    [other] = await api.handle_webhook(notice(fingerprint="", region="west"))
    [later] = await api.handle_webhook(
        notice(fingerprint="", starts="2026-09-01T00:00:00.123456002Z")
    )
    [actual] = await api.handle_webhook(notice(fingerprint=""))
    assert (await repo.get_job(other))["alert_status"] == "firing"
    assert (await repo.get_job(later))["alert_status"] == "firing"
    assert (await repo.get_job(actual))["alert_status"] == "resolved"


async def test_first_resolution_wins_and_its_retention_does_not_slide(monkeypatch):
    repo = InMemoryDiagnosisRepository()
    api = service(repo)
    now = datetime(2026, 12, 30, tzinfo=UTC)
    monkeypatch.setattr(diagnosis, "utc_now", lambda: now)
    await api.handle_webhook(notice(True))
    await api.handle_webhook(notice(True, fingerprint="expired"))
    await api.handle_webhook(notice(True, fingerprint="abandoned"))
    now += pending.RETENTION - timedelta(seconds=1)
    await api.handle_webhook(notice(True, end="2026-09-01T01:00:00Z"))
    await api.handle_webhook(notice(True, fingerprint="expired"))
    [matched] = await api.handle_webhook(notice())
    assert (await repo.get_job(matched))["resolved_at"] == "2026-09-01T00:15:00Z"
    now += timedelta(seconds=1)
    [late] = await api.handle_webhook(notice(fingerprint="expired"))
    assert (await repo.get_job(late))["alert_status"] == "firing"
    assert await repo.recover_stalled() == 0 and not repo._early


@pytest.fixture
async def stores():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Requires a dedicated PostgreSQL test database")
    name = "ordering_" + uuid4().hex
    admin = create_async_engine(url)
    db = create_async_engine(url, connect_args={"server_settings": {"search_path": name}})
    try:
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{name}"'))
        try:
            async with db.begin() as conn:
                assert await conn.scalar(text("SELECT current_schema()")) == name
                await conn.run_sync(Base.metadata.create_all)
            sessions = async_sessionmaker(db, expire_on_commit=False)
            yield (
                service(SQLAlchemyDiagnosisRepository(sessions)),
                service(SQLAlchemyDiagnosisRepository(sessions)),
                sessions,
            )
        finally:
            await db.dispose()
            async with admin.begin() as conn:
                # Only the randomly named schema created by this fixture.
                await conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
    finally:
        await admin.dispose()


async def total(sessions, table):
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(table))


@pytest.mark.integration
async def test_postgres_reversed_frozen_history_on_separate_api_instances(stores):
    writer, reader, sessions = stores
    await reversed_history(writer, reader)
    assert await total(sessions, PendingAlertResolution) == 0


@pytest.mark.integration
async def test_postgres_scope_rotation_and_first_recovery_time(stores):
    writer, reader, sessions = stores
    await scoped_recovery(writer, reader)
    assert await total(sessions, PendingAlertResolution) == 0
    await writer.handle_webhook(notice(True, fingerprint="different"))
    async with sessions() as s:
        first = await s.scalar(select(PendingAlertResolution))
        assert first is not None and len(first.cycle_digest) == 64
        assert set(first.__table__.columns.keys()) == {"cycle_digest", "resolved_at", "expires_at"}
    await reader.handle_webhook(notice(True, fingerprint="different", end="2026-09-01T01:00:00Z"))
    async with sessions() as s:
        again = await s.scalar(select(PendingAlertResolution))
        assert first.resolved_at == again.resolved_at and first.expires_at == again.expires_at


@pytest.mark.integration
async def test_postgres_simultaneous_resolution_and_redelivery_race(stores):
    writer, reader, sessions = stores

    async def race(n):
        key = f"race-{n}"
        tasks = [
            writer.handle_webhook(notice(fingerprint=key)),
            reader.handle_webhook(notice(True, fingerprint=key)),
        ]
        if n % 2:
            tasks.reverse()
        await asyncio.gather(*tasks)
        [job] = await writer.handle_webhook(notice(fingerprint=key))
        result = await reader.repository.get_job(job)
        assert result["alert_status"] == "resolved"
        assert result["notification_count"] == 2

    await asyncio.gather(*(race(n) for n in range(12)))
    assert await total(sessions, DiagnosisJob) == await total(sessions, OutboxEvent) == 12
    assert await total(sessions, PendingAlertResolution) == 0


@pytest.mark.integration
async def test_postgres_rollback_keeps_recovery_for_retry(stores, monkeypatch):
    writer, reader, sessions = stores
    await writer.handle_webhook(notice(True))

    def fail(*args):
        raise RuntimeError("simulated failure before commit")

    with monkeypatch.context() as local:
        local.setattr(reader.repository, "_new_outbox", fail)
        with pytest.raises(RuntimeError, match="before commit"):
            await reader.handle_webhook(notice())
    assert await total(sessions, DiagnosisJob) == await total(sessions, OutboxEvent) == 0
    assert await total(sessions, PendingAlertResolution) == 1
    [job] = await reader.handle_webhook(notice())
    assert (await writer.repository.get_job(job))["alert_status"] == "resolved"
    assert await total(sessions, PendingAlertResolution) == 0


@pytest.mark.integration
async def test_postgres_expiration_without_recovery_side_effects(stores):
    writer, reader, sessions = stores
    for key in ("a", "b", "c"):
        await writer.handle_webhook(notice(True, fingerprint=key))
    async with sessions.begin() as session:
        await session.execute(
            update(PendingAlertResolution).values(expires_at=datetime.now(UTC) - timedelta(days=1))
        )
    [expired] = await reader.handle_webhook(notice(fingerprint="a"))
    assert (await writer.repository.get_job(expired))["alert_status"] == "firing"
    await writer.handle_webhook(notice(True, fingerprint="b"))
    assert await writer.repository.recover_stalled() == 0
    assert await total(sessions, PendingAlertResolution) == 1
    [renewed] = await reader.handle_webhook(notice(fingerprint="b"))
    assert (await writer.repository.get_job(renewed))["alert_status"] == "resolved"


@pytest.mark.parametrize("early", [False, True])
async def test_historical_review_does_not_submit_proposals_after_recovery(monkeypatch, early):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.diagnosis_runner import DiagnosisRunner, aiops_service

    api = service(InMemoryDiagnosisRepository())
    if early:
        await api.handle_webhook(notice(True))
    [identifier] = await api.handle_webhook(notice())
    remediation = SimpleNamespace(propose=AsyncMock())
    intent = {
        "action_type": "restart_instance",
        "service_name": "checkout",
        "instance_id": "unit-1",
        "reason": "fixture",
    }

    async def execute(prompt, *, session_id):
        if early:
            assert "本周期已恢复" in prompt and "2026-09-01T00:15:00Z" in prompt
            assert "仍在 firing" not in prompt and "只读复盘" in prompt
        else:
            assert "仍在 firing" in prompt
            await api.handle_webhook(notice(True))
        yield {"type": "report", "report": "history", "remediation": intent}
        yield {"type": "remediation_proposed", "remediation": intent}

    monkeypatch.setattr(aiops_service, "execute", execute)
    result = await DiagnosisRunner(api.repository, remediation=remediation).run(
        identifier, identifier, "local"
    )
    assert result == "completed"
    job = await api.repository.get_job(identifier)
    assert job["report"] == "history" and job["alert_status"] == "resolved"
    assert all("remediation" not in row["payload"] for row in job["evidence"])
    assert job["evidence"][-1]["payload"]["reason"] == "alert_resolved"
    remediation.propose.assert_not_awaited()


async def check_resolution_guard(api, actions):
    [job] = await api.handle_webhook(notice())
    assert await api.repository.claim_job(job, job, "test", execution_token="lease") == "claimed"
    await api.handle_webhook(notice(True))
    with pytest.raises(ValueError, match="already resolved"):
        await actions.create(
            {"diagnosis_id": job, "idempotency_key": "action"}, True, execution_token="lease"
        )
    assert await actions.count_for_diagnosis(job) == 0


async def test_in_memory_rechecks_recovery_in_proposal_guard():
    from app.repositories.remediation import InMemoryRemediationRepository

    api = service(InMemoryDiagnosisRepository())
    actions = InMemoryRemediationRepository(api.repository)
    await check_resolution_guard(api, actions)
    assert not actions.outbox_events


@pytest.mark.integration
async def test_postgres_rechecks_recovery_under_proposal_row_lock(stores):
    from app.repositories.remediation import SQLAlchemyRemediationRepository

    writer, _, sessions = stores
    await check_resolution_guard(writer, SQLAlchemyRemediationRepository(sessions))
    assert await total(sessions, OutboxEvent) == 1


@pytest.mark.parametrize("phase", ["broker", "confirmation"])
async def test_publisher_records_which_phase_failed_without_storing_credentials(monkeypatch, phase):
    from loguru import logger

    from app.workers import outbox_publisher

    repo = InMemoryDiagnosisRepository()
    await service(repo).handle_webhook(notice())
    monkeypatch.setattr(outbox_publisher, "diagnosis_repository", repo)
    logs = []

    def fail(*args, **kwargs):
        raise ConnectionError("amqp://sample:never-log-this@localhost/ private-message")

    if phase == "broker":
        monkeypatch.setattr(outbox_publisher.celery_app, "send_task", fail)
    else:
        monkeypatch.setattr(outbox_publisher.celery_app, "send_task", lambda *a, **k: None)
        monkeypatch.setattr(repo, "mark_outbox_published", fail)
    sink = logger.add(logs.append)
    try:
        assert await outbox_publisher.publish_once("local") == 1
    finally:
        logger.remove(sink)
    [event] = repo._outbox.values()
    assert event["last_error"] == f"outbox_{phase}_failed:ConnectionError"
    assert event["status"] == "pending"
    assert "never-log-this" not in str(logs) and "private-message" not in str(logs)
