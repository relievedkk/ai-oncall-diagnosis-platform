"""Offline stream drill. No broker, credentials, model, or persisted tasks."""

import asyncio

import pytest
from prometheus_client import REGISTRY

from app.repositories.diagnosis import InMemoryDiagnosisRepository
from app.services.alert_diagnosis_service import AlertDiagnosisService


def _sample(name):
    value = REGISTRY.get_sample_value(f"oncall_diagnosis_{name}")
    assert value is not None
    return int(value)


async def test_32_subscribers_disconnect_and_complete_without_leaking_metrics(monkeypatch):
    repository = InMemoryDiagnosisRepository()
    service = AlertDiagnosisService(repository, inline_worker=False)
    task = await service.enqueue_manual("offline-drill", owner="drill", idempotency_key="single")
    original_read = repository.get_job_stream
    waiting, release = asyncio.Event(), asyncio.Event()
    arrived = 0
    baseline = _sample("subscribers")
    polls = _sample("poll_seconds_count")

    async def held_read(*args, **kwargs):
        nonlocal arrived
        arrived += 1
        if arrived == 32:
            waiting.set()
        await release.wait()
        return await original_read(*args, **kwargs)

    async def subscriber():
        return [event async for event in service.stream_job(task)]

    monkeypatch.setattr(repository, "get_job_stream", held_read)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        readers = [group.create_task(subscriber()) for _ in range(32)]
        await waiting.wait()
        assert _sample("subscribers") == baseline + 32
        for reader in readers[:8]:
            reader.cancel()
        await asyncio.gather(*readers[:8], return_exceptions=True)
        assert _sample("subscribers") == baseline + 24
        await repository.update_job(task, status="completed", attempt_count=1)
        release.set()

    assert all(reader.cancelled() for reader in readers[:8])
    assert all(reader.result()[-1]["_event_id"] == "terminal:1:completed" for reader in readers[8:])
    assert _sample("subscribers") == baseline
    assert _sample("poll_seconds_count") == polls + 32
    assert len(await repository.claim_outbox("drill")) == 1


async def test_failed_stream_read_is_counted_then_reconnect_delivers_terminal_event(monkeypatch):
    repository = InMemoryDiagnosisRepository()
    service = AlertDiagnosisService(repository, inline_worker=False)
    task = await service.enqueue_manual("reconnect-drill")
    original_read = repository.get_job_stream
    baseline = _sample("subscribers")
    polls = _sample("poll_seconds_count")

    async def disconnected(*args, **kwargs):
        raise ConnectionError("offline drill")

    with monkeypatch.context() as patch:
        patch.setattr(repository, "get_job_stream", disconnected)
        with pytest.raises(ConnectionError):
            await anext(service.stream_job(task))
    assert _sample("subscribers") == baseline
    assert _sample("poll_seconds_count") == polls + 1
    await repository.update_job(task, status="completed", attempt_count=1)
    assert repository.get_job_stream == original_read
    events = [e async for e in service.stream_job(task)]
    assert events[-1]["_event_id"] == "terminal:1:completed"
    assert _sample("subscribers") == baseline
    assert _sample("poll_seconds_count") == polls + 2
