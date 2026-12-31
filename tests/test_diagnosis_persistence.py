"""Diagnosis delivery and write fencing against a disposable PostgreSQL DB."""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import config
from app.db.models import DiagnosisJob, OutboxEvent
from app.repositories import diagnosis

pytestmark = pytest.mark.integration


@pytest.fixture
async def postgres_diagnosis():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not configured")
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    repository = diagnosis.SQLAlchemyDiagnosisRepository(sessions)
    job_id = "test-diagnosis-" + uuid4().hex
    await repository.create_or_get_job_and_enqueue(
        {"diagnosis_id": job_id, "event_key": job_id, "trigger": "manual", "status": "queued", "alert_status": "not_applicable", "service": "manual", "alert": {}},
        "diagnosis.default",
    )
    try:
        yield repository, sessions, job_id
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(DiagnosisJob).where(DiagnosisJob.diagnosis_id == job_id))
        await engine.dispose()


async def test_postgres_duplicate_request_has_one_outbox(postgres_diagnosis):
    repository, sessions, job_id = postgres_diagnosis
    duplicate, created = await repository.create_or_get_job_and_enqueue(
        {"diagnosis_id": job_id, "event_key": job_id, "service": "manual"}, "diagnosis.default"
    )
    assert not created
    assert duplicate["diagnosis_id"] == job_id
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.diagnosis_id == job_id)) == 1


async def test_usage_persists_across_attempts_and_is_fenced(postgres_diagnosis):
    from app.core.model_protection import UsageCapture

    repository, sessions, job_id = postgres_diagnosis
    usage = UsageCapture(input_tokens=160, output_tokens=20, calls=1, calls_with_usage=1)
    for attempt in ("one", "two"):
        assert await repository.claim_job(job_id, attempt, "w", execution_token=attempt) == "claimed"
        assert await repository.reserve_model_budget(
            job_id, execution_token=attempt, input_bytes=210, max_calls=5, max_input_bytes=4096
        )
        with pytest.raises(diagnosis.DiagnosisLeaseLostError):
            await repository.update_job(job_id, usage=usage, execution_token="stale")
        if attempt == "one":
            await repository.update_job(job_id, usage=usage, execution_token=attempt, error="retry")
            await repository.prepare_retry(job_id, "retry", execution_token=attempt)
        else:
            await repository.update_job(job_id, usage=usage, execution_token=attempt, status="completed")
    async with sessions() as session:
        job = await session.get(DiagnosisJob, job_id)
        assert job.metered_calls == job.model_calls == 2
        assert (job.input_tokens, job.output_tokens) == (320, 40)


async def test_postgres_stale_execution_cannot_write_or_retry(postgres_diagnosis, monkeypatch):
    repository, _sessions, job_id = postgres_diagnosis
    now = datetime.now(UTC)
    monkeypatch.setattr(diagnosis, "utc_now", lambda: now)
    assert await repository.claim_job(job_id, "same-task", "a", execution_token="a") == "claimed"
    now += timedelta(seconds=1000)
    assert await repository.claim_job(job_id, "same-task", "b", execution_token="b") == "claimed"
    assert not await repository.heartbeat(job_id, "same-task", execution_token="a")
    for operation in (
        repository.record_event(job_id, {"type": "report", "report": "old"}, execution_token="a"),
        repository.update_job(job_id, status="completed", execution_token="a"),
        repository.prepare_retry(job_id, "old", execution_token="a"),
        repository.mark_dead_lettered(job_id, "old", execution_token="a"),
        repository.skip_remaining_steps(job_id, "old", execution_token="a"),
    ):
        with pytest.raises(diagnosis.DiagnosisLeaseLostError):
            await operation
    job = await repository.get_job(job_id)
    assert job["status"] == "running"
    assert job["evidence"] == []
    assert job["report"] == ""
    assert await repository.heartbeat(job_id, "same-task", execution_token="b")
    await repository.record_event(job_id, {"type": "report", "report": "current"}, execution_token="b")
    await repository.update_job(job_id, status="completed", execution_token="b")
    assert (await repository.get_job(job_id))["report"] == "current"


async def test_postgres_concurrent_claim_has_one_owner(postgres_diagnosis):
    repository, _sessions, job_id = postgres_diagnosis
    claims = await asyncio.gather(
        repository.claim_job(job_id, "task", "a", execution_token="a"),
        repository.claim_job(job_id, "task", "b", execution_token="b"),
    )
    assert sorted(claims) == ["busy", "claimed"]
    assert (await repository.get_job(job_id))["attempt_count"] == 1


async def _publish_initial(sessions, job_id):
    async with sessions.begin() as session:
        event = await session.scalar(select(OutboxEvent).where(OutboxEvent.diagnosis_id == job_id))
        event.status = "published"
        event.published_at = diagnosis.utc_now()


async def test_postgres_expired_recovery_skips_locked_and_fences_old_owner(
    postgres_diagnosis, monkeypatch
):
    repository, sessions, job_id = postgres_diagnosis
    await _publish_initial(sessions, job_id)
    now = datetime.now(UTC)
    monkeypatch.setattr(diagnosis, "utc_now", lambda: now)
    await repository.claim_job(job_id, "job", "worker", execution_token="old")
    now += timedelta(seconds=config.diagnosis_lease_seconds + 1)
    assert (await repository.get_operational_metrics())["expired_leases"] >= 1
    async with sessions.begin() as session:
        await session.get(DiagnosisJob, job_id, with_for_update=True)
        assert await asyncio.wait_for(repository.recover_stalled(), timeout=5) == 0
    results = await asyncio.gather(repository.recover_stalled(), repository.recover_stalled())
    assert sorted(results) == [0, 1]
    with pytest.raises(diagnosis.DiagnosisLeaseLostError):
        await repository.update_job(job_id, execution_token="old", status="completed")
    async with sessions() as session:
        job = await session.get(DiagnosisJob, job_id)
        assert (job.status, job.execution_token, job.lease_expires_at) == ("queued", None, None)
        events = list(await session.scalars(select(OutboxEvent).where(
            OutboxEvent.diagnosis_id == job_id, OutboxEvent.status == "pending"
        )))
        assert [event.event_type for event in events] == ["diagnosis.recovered"]
    assert await repository.claim_job(job_id, "job", "other", execution_token="new") == "claimed"


async def test_postgres_delayed_retry_and_dead_letter_commit_atomically(
    postgres_diagnosis, monkeypatch
):
    repository, sessions, job_id = postgres_diagnosis
    await _publish_initial(sessions, job_id)
    now = datetime.now(UTC)
    monkeypatch.setattr(diagnosis, "utc_now", lambda: now)
    monkeypatch.setattr(config, "celery_task_max_retries", 1)
    await repository.claim_job(job_id, "job", "worker", execution_token="first")
    with monkeypatch.context() as patch:
        settle = repository._settle_attempt

        def interrupted(*args, **kwargs):
            settle(*args, **kwargs)
            raise RuntimeError("transaction interrupted")

        patch.setattr(repository, "_settle_attempt", interrupted)
        with pytest.raises(RuntimeError, match="transaction interrupted"):
            await repository.prepare_retry(job_id, "offline", execution_token="first")
    assert (await repository.get_job(job_id))["status"] == "running"
    await repository.prepare_retry(job_id, "offline", execution_token="first")
    assert await repository.claim_job(job_id, job_id, "old-message") == "busy"
    async with sessions.begin() as session:
        retry = (await session.scalars(select(OutboxEvent).where(
            OutboxEvent.diagnosis_id == job_id, OutboxEvent.status == "pending",
        ))).one()
        assert retry.available_at == now + timedelta(seconds=10)
        assert retry.payload["attempt"] == 1
        retry.status = "published"
    now += timedelta(seconds=config.diagnosis_retry_stale_seconds + 1)
    assert await repository.recover_stalled() == 0
    delivery = diagnosis.retry_delivery_id(job_id, 1)
    assert await repository.claim_job(job_id, delivery, "worker", execution_token="second") == "claimed"
    await repository.prepare_retry(job_id, "offline", execution_token="second")
    assert (await repository.get_job(job_id))["status"] == "dead_lettered"
    async with sessions() as session:
        dead = (await session.scalars(select(OutboxEvent).where(
            OutboxEvent.diagnosis_id == job_id, OutboxEvent.status == "pending",
        ))).one()
        assert dead.queue_name == config.celery_dead_letter_queue
        assert dead.payload["retries"] == 1


async def test_postgres_legacy_retry_recovered_once(postgres_diagnosis, monkeypatch):
    repository, sessions, job_id = postgres_diagnosis
    await _publish_initial(sessions, job_id)
    now = datetime.now(UTC)
    monkeypatch.setattr(diagnosis, "utc_now", lambda: now)
    await repository.claim_job(job_id, "job", "worker", execution_token="old")
    await repository.update_job(job_id, status="retrying", lease_expires_at=None)
    assert await repository.recover_stalled() == 0
    now += timedelta(seconds=config.diagnosis_retry_stale_seconds + 1)
    assert await repository.recover_stalled() == 1
    assert await repository.recover_stalled() == 0
    assert (await repository.get_job(job_id))["status"] == "queued"


async def test_postgres_interrupted_requeue_enforces_budget(postgres_diagnosis, monkeypatch):
    repository, sessions, job_id = postgres_diagnosis
    await _publish_initial(sessions, job_id)
    monkeypatch.setattr(config, "celery_task_max_retries", 1)
    await repository.claim_job(job_id, "task", "worker", execution_token="old")
    await repository.update_job(job_id, status="interrupted", execution_token="old")
    assert await repository.requeue_interrupted(job_id, config.celery_default_queue)
    with pytest.raises(diagnosis.DiagnosisLeaseLostError):
        await repository.update_job(job_id, status="completed", execution_token="old")
    await repository.claim_job(job_id, "task", "worker", execution_token="new")
    await repository.update_job(job_id, status="interrupted", execution_token="new")
    assert not await repository.requeue_interrupted(job_id, config.celery_default_queue)
    assert (await repository.get_job(job_id))["status"] == "dead_lettered"
    assert await repository.requeue_dead_lettered(job_id, config.celery_default_queue)
    assert await repository.claim_job(job_id, "task", "operator-replay") == "claimed"


async def test_postgres_stream_polls_report_only_after_terminal_status(postgres_diagnosis):
    from sqlalchemy import event

    repository, sessions, job_id = postgres_diagnosis
    await repository.claim_job(job_id, "job", "worker", execution_token="worker")
    await repository.record_event(
        job_id, {"type": "report", "report": "partial"}, execution_token="worker"
    )
    statements = []
    engine = sessions.kw["bind"].sync_engine

    def capture_statement(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture_statement)
    try:
        assert (await repository.get_job_stream(job_id))["report"] == ""
        assert all("diagnosis_reports" not in sql for sql in statements)
        await repository.update_job(job_id, status="completed", execution_token="worker")
        assert (await repository.get_job_stream(job_id))["report"] == "partial"
        assert any("diagnosis_reports" in sql for sql in statements)
    finally:
        event.remove(engine, "before_cursor_execute", capture_statement)


async def test_postgres_dead_letter_replay_is_atomic(postgres_diagnosis):
    repository, sessions, job_id = postgres_diagnosis
    await repository.claim_job(job_id, "old", "worker", execution_token="old")
    await repository.mark_dead_lettered(job_id, "failure", execution_token="old")
    assert await repository.claim_job(job_id, "duplicate", "worker") == "dead_lettered"
    results = await asyncio.gather(*(repository.requeue_dead_lettered(job_id, "diagnosis.default") for _ in range(2)))
    assert sorted(results) == [False, True]
    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.diagnosis_id == job_id)) == 2
    assert await repository.claim_job(job_id, "replay", "worker", execution_token="new") == "claimed"
    assert not await repository.heartbeat(job_id, "old", execution_token="old")


async def test_operator_cli_requeues_dead_letter_once(postgres_diagnosis):
    import subprocess
    import sys
    repository, _sessions, job_id = postgres_diagnosis
    await repository.claim_job(job_id, "old", "worker", execution_token="old")
    await repository.mark_dead_lettered(job_id, "failure", execution_token="old")
    environment = {**os.environ, "DATABASE_URL": os.environ["TEST_DATABASE_URL"]}
    command = [sys.executable, "-m", "app.tasks.replay_dead_letter", job_id]
    first = await asyncio.to_thread(subprocess.run, command, env=environment, capture_output=True, text=True, timeout=20)
    assert first.returncode == 0, first.stderr
    assert (await repository.get_job(job_id))["status"] == "queued"
    duplicate = await asyncio.to_thread(subprocess.run, command, env=environment, capture_output=True, text=True, timeout=20)
    assert duplicate.returncode == 1


async def test_outbox_reclaim_fences_same_instance_after_restart(postgres_diagnosis):
    repo, sessions, job_id = postgres_diagnosis
    event = next(x for x in await repo.claim_outbox("publisher") if x["diagnosis_id"] == job_id)
    key = event["id"]
    old = ("publisher", event["attempts"])
    async with sessions.begin() as session:
        row = await session.get(OutboxEvent, key)
        row.locked_at = datetime.now(UTC) - timedelta(minutes=6)
    newer = next(x for x in await repo.claim_outbox("publisher") if x["id"] == key)
    assert not await repo.mark_outbox_published(key, claim=old)
    assert not await repo.mark_outbox_failed(key, "late", claim=old)
    assert await repo.mark_outbox_published(key, claim=("publisher", newer["attempts"]))
    assert not await repo.mark_outbox_failed(key, "late", claim=old)


async def test_redelivery_upgrade_silence_and_visibility(postgres_diagnosis):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from app.db.models import AlertSilence
    from app.services.incident_groups import incidents, silence, SilenceDecision
    from app.services.diagnosis_trace import workflow_trace
    from app.services.reliability import service_objectives

    repo, sessions, job_id = postgres_diagnosis
    now = datetime.now(UTC)
    payload = dict(status="firing", labels={"instance":"db-1"}, startsAt=now.isoformat(), fingerprint=job_id)
    values = dict(trigger="alertmanager", alert_status="firing", alert_name="Latency", service=job_id,
                  severity="warning", alert=payload, event_key=job_id, status="queued", diagnosis_id=job_id,
                  fingerprint=job_id)
    async with sessions.begin() as session:
        job = await session.get(DiagnosisJob,job_id)
        for key, value in values.items():
            setattr(job, "alert_payload" if key=="alert" else key, value)
    user = SimpleNamespace(user_id=1,display_name="Duty")
    cmd = SilenceDecision(version=0, minutes=15, reason="maintenance")

    async def decide():
        async with sessions.begin() as session:
            return await silence(session, await session.get(DiagnosisJob,job_id),user,cmd,now)

    actor = ("u", False, frozenset([job_id]))
    try:
        results = await asyncio.gather(decide(),decide(),return_exceptions=True)
        assert sum(isinstance(r,HTTPException) and r.status_code==409 for r in results) == 1
        async with sessions() as session:
            report = await incidents(session,actor,now,24,15,"muted","",0,20)
            assert report["items"][0]["silence"]["version"] == 1
            assert report["items"][0]["jobs"][0]["instance"] == "db-1"
            hidden = await incidents(session, ("x",False,frozenset()),now,24,15,"all","",0,20)
            assert not hidden["items"]
        await asyncio.gather(*(repo.create_or_get_job_and_enqueue(
            dict(values,severity=("critical" if i==1 else "warning")),"urgent") for i in range(5)))
        async with sessions() as session:
            report = await incidents(session,actor,now,24,15,"active","",0,20)
            assert report["critical"] == 1 and report["notifications"] == 6
            assert await session.scalar(select(OutboxEvent.queue_name).where(
                OutboxEvent.diagnosis_id == job_id)) == config.celery_critical_queue
            assert not report["items"][0]["mutable"]
            trace = await workflow_trace(session,await session.get(DiagnosisJob,job_id),False)
            assert len(trace["trace_id"])==32 and "db-1" not in str(trace)
            assert len([s for s in trace["spans"] if s["kind"]=="publish"])==1
            objectives = await service_objectives(session,actor,datetime.now(UTC),7)
            assert objectives["items"][0]["pending"] == 1
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(AlertSilence).where(AlertSilence.service==job_id))
