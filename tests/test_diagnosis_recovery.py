"""Recovery fault injection without an external broker, model or database."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.config import config
from app.repositories import diagnosis
from app.tasks import diagnosis as task
from app.workers import outbox_publisher


@pytest.fixture
def clock(monkeypatch):
    now = datetime(2026, 11, 13, tzinfo=UTC)
    monkeypatch.setattr(diagnosis, "utc_now", lambda: now)

    def advance(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)

    return advance


async def _start(repo, key="case", severity="critical"):
    await repo.create_or_get_job({
        "diagnosis_id": key, "event_key": key, "status": "queued", "severity": severity,
    })
    assert await repo.claim_job(key, key, "worker", execution_token="first") == "claimed"


async def test_lease_recovery_is_bounded_and_fences_previous_worker(clock):
    repo = diagnosis.InMemoryDiagnosisRepository()
    await _start(repo)
    await _start(repo, "other", None)
    assert await repo.reserve_model_budget(
        "case", execution_token="first", input_bytes=10, max_calls=1, max_input_bytes=10
    )
    clock(config.diagnosis_lease_seconds - 1)
    assert await repo.recover_stalled() == 0
    assert await repo.heartbeat("other", "other", execution_token="first")
    clock(1)
    assert (await repo.get_operational_metrics())["expired_leases"] == 1
    assert sorted(await asyncio.gather(repo.recover_stalled(), repo.recover_stalled())) == [0, 1]
    with pytest.raises(diagnosis.DiagnosisLeaseLostError):
        await repo.prepare_retry("case", "late failure", execution_token="first")
    with pytest.raises(diagnosis.DiagnosisLeaseLostError):
        await repo.record_event("case", {"type": "report", "report": "old"}, execution_token="first")
    assert (await repo.get_job("other"))["status"] == "running"
    assert (await repo.get_operational_metrics())["expired_leases"] == 0
    [event] = await repo.claim_outbox("publisher")
    assert event["queue_name"] == config.celery_critical_queue
    assert event["event_type"] == "diagnosis.recovered"
    await repo.mark_outbox_published(event["id"])
    assert await repo.claim_job("case", "case", "second", execution_token="second") == "claimed"
    assert not await repo.reserve_model_budget(
        "case", execution_token="second", input_bytes=1, max_calls=1, max_input_bytes=10
    )
    clock(config.diagnosis_lease_seconds + 1)
    assert await repo.recover_stalled(limit=1) == 1
    assert await repo.recover_stalled(limit=1) == 1
    assert await repo.recover_stalled() == 0
    assert {event["queue_name"] for event in await repo.claim_outbox("publisher")} == {
        config.celery_critical_queue, config.celery_default_queue,
    }


async def test_recovery_only_compensates_legacy_uncovered_retries(clock):
    repo = diagnosis.InMemoryDiagnosisRepository()
    await _start(repo, "legacy")
    await repo.update_job("legacy", status="retrying", lease_expires_at=None, error="offline")
    await _start(repo, "new")
    await repo.prepare_retry("new", "offline", execution_token="first")
    clock(config.diagnosis_retry_stale_seconds - 1)
    assert await repo.recover_stalled() == 0
    clock(1)
    assert await repo.recover_stalled() == 1
    assert (await repo.get_job("legacy"))["status"] == "queued"
    assert (await repo.get_job("new"))["status"] == "retrying"
    events = await repo.claim_outbox("publisher")
    assert sorted(event["diagnosis_id"] for event in events) == ["legacy", "new"]
    for event in events:
        await repo.mark_outbox_published(event["id"])
    clock(config.diagnosis_retry_stale_seconds)
    assert await repo.recover_stalled() == 0


@pytest.mark.parametrize("expired", [True, False])
async def test_retry_and_dead_letter_survive_broker_failure_without_resetting_budget(
    clock, monkeypatch, expired
):
    repo = diagnosis.InMemoryDiagnosisRepository()
    monkeypatch.setattr(config, "celery_task_max_retries", 1)
    monkeypatch.setattr(outbox_publisher, "diagnosis_repository", repo)
    sent = []

    def send_task(name, **kwargs):
        sent.append((name, kwargs))
        if len(sent) == 1:
            raise ConnectionError("broker disconnected")

    monkeypatch.setattr(outbox_publisher.celery_app, "send_task", send_task)
    await _start(repo)
    await repo.prepare_retry("case", "temporary", execution_token="first")
    assert await repo.claim_job("case", "case", "old-duplicate") == "busy"
    with pytest.raises(diagnosis.DiagnosisLeaseLostError):
        await repo.prepare_retry("case", "duplicate", execution_token="first")
    clock(9)
    assert await outbox_publisher.publish_once("publisher") == 0
    assert (await repo.get_operational_metrics())["outbox_oldest_pending_seconds"] == 0
    clock(1)
    assert await outbox_publisher.publish_once("publisher") == 1
    assert (await repo.get_operational_metrics())["outbox_oldest_pending_seconds"] == 10
    assert await outbox_publisher.publish_once("publisher") == 0
    clock(2)
    assert await outbox_publisher.publish_once("publisher") == 1
    assert sent[0] == sent[1]
    assert sent[1][1]["routing_key"] == "critical"
    assert sent[1][1]["task_id"] == "case:after:1"
    assert await repo.claim_job("case", "case:after:1", "second", execution_token="second") == "claimed"
    if expired:
        clock(config.diagnosis_lease_seconds)
        assert await repo.claim_job("case", "case", "late") == "busy"
        assert await repo.recover_stalled() == 1
    else:
        await repo.prepare_retry("case", "permanent", execution_token="second")
    assert (await repo.get_job("case"))["status"] == "dead_lettered"
    assert await repo.recover_stalled() == 0
    assert await repo.claim_job("case", "case", "late") == "dead_lettered"
    assert await outbox_publisher.publish_once("publisher") == 1
    name, envelope = sent[2]
    assert name == diagnosis.DEAD_LETTER_TASK_NAME
    assert envelope["kwargs"]["payload"]["retries"] == 1
    assert envelope["routing_key"] == "dead"
    assert envelope["task_id"] == "dead-case-1"
    assert await repo.requeue_dead_lettered("case", config.celery_default_queue)
    assert await repo.claim_job("case", "case", "operator-replay") == "claimed"


async def test_interrupted_requeue_revokes_authority_and_respects_budget(monkeypatch):
    repo = diagnosis.InMemoryDiagnosisRepository()
    monkeypatch.setattr(config, "celery_task_max_retries", 1)
    await _start(repo)
    await repo.update_job("case", status="interrupted", execution_token="first")
    assert await repo.requeue_interrupted("case", config.celery_critical_queue)
    with pytest.raises(diagnosis.DiagnosisLeaseLostError):
        await repo.update_job("case", status="completed", execution_token="first")
    [event] = await repo.claim_outbox("publisher")
    await repo.mark_outbox_published(event["id"])
    await repo.claim_job("case", "case", "second", execution_token="second")
    await repo.update_job("case", status="interrupted", execution_token="second")
    assert not await repo.requeue_interrupted("case", config.celery_critical_queue)
    assert (await repo.get_job("case"))["status"] == "dead_lettered"
    [dead] = await repo.claim_outbox("publisher")
    assert dead["queue_name"] == config.celery_dead_letter_queue


async def test_completed_execution_retains_audit_link_without_write_authority():
    repo = diagnosis.InMemoryDiagnosisRepository()
    await _start(repo)
    await repo.update_job("case", status="completed", execution_token="first")
    assert (await repo.get_job("case"))["execution_token"] == "first"
    with pytest.raises(diagnosis.DiagnosisLeaseLostError):
        await repo.update_job("case", status="running", execution_token="first")


async def test_old_retry_cannot_skip_later_backoff_and_dead_letter_error_is_bounded(monkeypatch):
    repo = diagnosis.InMemoryDiagnosisRepository()
    monkeypatch.setattr(config, "celery_task_max_retries", 2)
    await _start(repo)
    await repo.prepare_retry("case", "offline", execution_token="first")
    await repo.claim_job("case", "case:after:1", "worker", execution_token="second")
    await repo.prepare_retry("case", "offline", execution_token="second")
    assert await repo.claim_job("case", "case:after:1", "stale") == "busy"
    await repo.claim_job("case", "case:after:2", "worker", execution_token="third")
    error = "Authorization: Bearer fake-secret-987654321 " + "x" * 5000
    await repo.prepare_retry("case", error, execution_token="third")
    [dead] = await repo.claim_outbox("publisher")
    assert "fake-secret" not in dead["payload"]["error"]
    assert len(dead["payload"]["error"]) <= 2048


def test_worker_schedules_retry_only_through_repository(monkeypatch):
    repo = diagnosis.InMemoryDiagnosisRepository()

    async def failed(diagnosis_id, task_id, worker_name, *, execution_token, retry_managed):
        assert retry_managed
        await repo.claim_job(diagnosis_id, task_id, worker_name, execution_token=execution_token)
        raise RuntimeError("dependency unavailable")

    with asyncio.Runner() as runner:
        monkeypatch.setattr(task, "_run_async", runner.run)
        monkeypatch.setattr(task, "diagnosis_repository", repo)
        monkeypatch.setattr(task._runner, "run", failed)
        runner.run(repo.create_or_get_job({
            "diagnosis_id": "case", "event_key": "case", "status": "queued",
        }))
        assert task.run_diagnosis.run("case") == "failure_recorded"
        assert (runner.run(repo.get_job("case")))["status"] == "retrying"
        assert len(repo._outbox) == 1


def test_transient_claim_failure_retries_without_an_execution_token(monkeypatch):
    from unittest.mock import Mock

    sessions = Mock()
    sessions.begin.side_effect = OSError("disconnected")
    repository = diagnosis.SQLAlchemyDiagnosisRepository(sessions)
    retry = Mock(return_value=RuntimeError("scheduled"))
    monkeypatch.setattr(config, "celery_task_max_retries", 0)
    with asyncio.Runner() as runner:
        monkeypatch.setattr(task, "_run_async", runner.run)
        monkeypatch.setattr(task._runner, "repository", repository)
        monkeypatch.setattr(task.run_diagnosis, "retry", retry)
        with pytest.raises(RuntimeError, match="scheduled"):
            task.run_diagnosis.run("case")
    retry.assert_called_once()
    assert retry.call_args.kwargs["countdown"] == 10
    assert retry.call_args.kwargs["max_retries"] == config.diagnosis_delivery_max_retries
    assert isinstance(retry.call_args.kwargs["exc"], diagnosis.DiagnosisClaimUnavailableError)


def test_persistence_retry_limit_waits_before_rejecting_back_to_broker(monkeypatch):
    from unittest.mock import Mock

    delivery = Mock()
    delivery.request.retries = config.diagnosis_delivery_max_retries
    wait = Mock()
    monkeypatch.setattr(task.time, "sleep", wait)
    with pytest.raises(task.Reject) as caught:
        task._retry_persistence(delivery, OSError("offline"))
    assert caught.value.requeue is True
    assert wait.call_args.args[0] > 0
    delivery.retry.assert_not_called()


async def test_sweep_and_publish_recover_from_transient_database_errors(monkeypatch):
    sweep = AsyncMock(side_effect=ConnectionError("offline"))
    publish = AsyncMock(side_effect=[ConnectionError("offline"), asyncio.CancelledError()])
    monkeypatch.setattr(outbox_publisher.diagnosis_repository, "recover_stalled", sweep)
    monkeypatch.setattr(outbox_publisher, "publish_once", publish)
    monkeypatch.setattr(outbox_publisher.database_manager, "initialize", AsyncMock())
    close = AsyncMock()
    monkeypatch.setattr(outbox_publisher.database_manager, "close", close)
    monkeypatch.setattr(config, "outbox_poll_interval_seconds", 0)
    with pytest.raises(asyncio.CancelledError):
        await outbox_publisher.run_forever()
    assert sweep.await_count == 1 and publish.await_count == 2
    close.assert_awaited_once()
