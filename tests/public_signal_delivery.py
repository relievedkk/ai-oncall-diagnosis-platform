"""Subprocess for test_public_signal_delivery. No deployment credentials or model."""

import asyncio
import ipaddress
import json
import os
import re
import sys
import threading
import traceback
from collections import Counter
from pathlib import Path
from unittest.mock import patch


def isolate_replay():
    if not sys.flags.isolated or Path(".env").exists() or not __debug__:
        raise RuntimeError("Use the isolated pytest launcher")
    assert re.fullmatch(
        r"postgresql\+asyncpg://replay:[0-9a-f]{48}@127\.0\.0\.1:\d+/signals",
        os.environ["DATABASE_URL"],
    )
    assert re.fullmatch(
        r"amqp://replay:[0-9a-f]{48}@127\.0\.0\.1:\d+//", os.environ["CELERY_BROKER_URL"]
    )

    def local_only(event, args):
        if event == "socket.connect" and isinstance(args[1], tuple):
            if not ipaddress.ip_address(args[1][0]).is_loopback:
                raise RuntimeError("External network forbidden during replay")

    sys.addaudithook(local_only)


async def _intake():
    import httpx
    from fastapi import FastAPI

    from app.api.alerts import router
    from app.config import config
    from app.evaluation.signal_replay import deliveries
    from app.evaluation.signal_sources import frozen_history

    app = FastAPI()
    app.include_router(router, prefix="/api")
    periods = []
    expected = {}
    notifications = 0
    early = 0
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://offline.test",
        headers={"Authorization": "Bearer " + config.alertmanager_webhook_token},
        trust_env=False,
    ) as client:

        async def post(batch):
            nonlocal notifications
            response = await client.post(
                "/api/alerts/webhook", json=batch.model_dump(mode="json", by_alias=True)
            )
            assert response.status_code == 202
            notifications += len(batch.alerts)
            return response.json()["diagnosis_ids"]

        for index, event in enumerate(frozen_history()["incidents"]):
            for first, again, recovery in zip(
                deliveries(event, "firing"),
                deliveries(event, "firing", alternate_time=True),
                deliveries(event, "resolved"),
                strict=True,
            ):
                if index % 2 == 0:
                    assert await asyncio.gather(post(recovery), post(recovery)) == [[], []]
                    early += len(first.alerts)
                jobs, retried = await asyncio.gather(post(first), post(again))
                assert jobs == retried and len(first.alerts) == len(jobs)
                for job, alert in zip(jobs, first.alerts, strict=True):
                    assert job not in expected
                    route = "critical" if alert.labels["severity"] == "critical" else "default"
                    expected[job] = (alert.labels["service"], event["end"], route)
                periods.append((first, recovery if index % 2 else None, jobs))

        for first, recovery, jobs in periods:
            if recovery is not None:
                assert await asyncio.gather(post(recovery), post(recovery)) == [[], []]
            assert await post(first) == jobs
    return expected, notifications, early


class PublisherStopped(BaseException):
    """Simulate abrupt process loss without the publisher's normal exception path."""


async def _publish(total):
    from sqlalchemy import text

    from app.db.session import database_manager
    from app.repositories.diagnosis import diagnosis_repository as repo
    from app.workers.outbox_publisher import publish_once

    lost = []

    async def after_confirm(event_id, *, claim):
        lost.append((event_id, claim))
        raise PublisherStopped()

    with patch.object(repo, "mark_outbox_published", after_confirm):
        try:
            await publish_once("interrupted")
        except PublisherStopped:
            pass
    assert len(lost) == 1

    async def drain():
        count = 0
        for _ in range(total + 1):
            claimed = await asyncio.gather(publish_once("blue"), publish_once("green"))
            if not sum(claimed):
                return count
            count += sum(claimed)
        raise AssertionError("outbox failed to drain")

    # Fresh claims must not be stolen. Age only the abandoned claims in this
    # disposable database instead of waiting five minutes or changing clocks.
    before = await drain()
    async with database_manager.engine.begin() as connection:
        aged = await connection.execute(
            text(
                "UPDATE outbox_events SET locked_at = now() - interval '6 minutes' "
                "WHERE status='publishing' AND locked_by='interrupted'"
            )
        )
        assert 0 < aged.rowcount == total - before
    assert await drain() == total - before
    event_id, claim = lost[0]
    assert not await repo.mark_outbox_failed(event_id, "late failure", claim=claim)
    return aged.rowcount


async def _empty_database():
    """Wait for this test's ephemeral PostgreSQL and refuse nonempty targets."""
    import asyncpg

    url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg:", "postgresql:", 1)
    deadline = asyncio.get_running_loop().time() + 45
    while True:
        try:
            connection = await asyncpg.connect(url, timeout=3, command_timeout=5)
            break
        except (OSError, asyncpg.CannotConnectNowError, asyncpg.ConnectionDoesNotExistError):
            if asyncio.get_running_loop().time() >= deadline:
                raise
            await asyncio.sleep(0.3)
    try:
        assert await connection.fetchval(
            "SELECT current_database() = 'signals' AND current_user = 'replay' "
            "AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_tables WHERE schemaname='public')"
        )
    finally:
        await connection.close(timeout=5)


def _migrate(root: Path):
    """Reproduce the real release schema instead of creating tables from the ORM."""
    from alembic import command
    from alembic.config import Config

    from app.config import config

    assert str(config.database_url) == os.environ["DATABASE_URL"]
    asyncio.run(_empty_database())
    settings = Config(str(root / "alembic.ini"))
    settings.set_main_option("script_location", str(root / "migrations").replace("%", "%%"))
    settings.set_main_option("prepend_sys_path", str(root).replace("%", "%%"))
    command.upgrade(settings, "head")
    command.check(settings)


async def _seed():
    from app.db.session import database_manager

    try:
        await database_manager.initialize()
        expected, notifications, early = await _intake()
        recovered = await _publish(len(expected))
        return expected, notifications, early, recovered
    finally:
        # The embedded worker owns a different event loop.
        await database_manager.close()


def _consume(expected):
    from celery.contrib.testing.worker import start_worker
    from celery.signals import task_postrun

    from app.celery_app import celery_app
    from app.config import config
    from app.db.session import database_manager
    from app.services.diagnosis_runner import aiops_service
    from app.tasks import diagnosis

    done = threading.Event()
    deliveries = []
    runs = Counter()

    async def offline_workflow(prompt, *, session_id):
        job = session_id.removeprefix("aiops:")
        assert expected[job][0] in prompt
        assert "本周期已恢复" in prompt and expected[job][1] in prompt
        runs[job] += 1
        yield {"type": "report", "report": "Offline delivery verification " + job}

    def recorded(task_id, task, retval, state, **kwargs):
        if task.name != "app.tasks.diagnosis.run_diagnosis":
            return
        deliveries.append((task_id, task.request.delivery_info["routing_key"], retval, state))
        if len(deliveries) >= len(expected) + 1 or state != "SUCCESS":
            done.set()

    task_postrun.connect(recorded, weak=False)
    try:
        with (
            patch.object(aiops_service, "execute", offline_workflow),
            start_worker(
                celery_app,
                perform_ping_check=False,
                loglevel="ERROR",
                pool="solo",
                queues=[config.celery_critical_queue, config.celery_default_queue],
                shutdown_timeout=25,
            ),
        ):
            assert done.wait(115)
    finally:
        task_postrun.disconnect(recorded)
        loop = diagnosis._worker_loop
        if loop and not loop.is_running():
            loop.run_until_complete(database_manager.close())
            loop.close()
    assert runs == Counter(expected.keys())
    assert all(
        state == "SUCCESS" and expected[job][2] == route for job, route, _, state in deliveries
    )
    states = Counter(entry[2] for entry in deliveries)
    assert states == {"completed": len(expected), "already_completed": 1}
    with celery_app.connection_for_read() as connection:
        channel = connection.channel()
        remaining = sum(
            channel.queue_declare(queue=queue.name, passive=True).message_count
            for queue in celery_app.conf.task_queues
        )
        channel.close()
    assert remaining == 0
    return {
        "broker_deliveries": len(deliveries),
        "completed": states["completed"],
        "duplicate_ignored": states["already_completed"],
        "remaining": remaining,
    }


async def _verify(expected):
    from sqlalchemy import select

    from app.core.operation_trace import span_id
    from app.db.models import DiagnosisJob, DiagnosisReport, OutboxEvent, PendingAlertResolution
    from app.db.session import database_manager
    from app.models.alerts import canonical_alert_timestamp

    try:
        async with database_manager.session_factory() as session:
            assert await session.scalar(select(PendingAlertResolution).limit(1)) is None
            jobs = list(await session.scalars(select(DiagnosisJob)))
            reports = list(await session.scalars(select(DiagnosisReport)))
            outbox = list(await session.scalars(select(OutboxEvent)))
            assert {j.diagnosis_id for j in jobs} == set(expected)
            assert {r.diagnosis_id for r in reports} == set(expected)
            assert all(
                r.content == "Offline delivery verification " + r.diagnosis_id for r in reports
            )
            assert Counter(e.diagnosis_id for e in outbox) == Counter(expected.keys())
            assert all(e.status == "published" and not e.last_error for e in outbox)
            events = {e.diagnosis_id: e.id for e in outbox}
            for job in jobs:
                key = job.diagnosis_id
                service, end, _ = expected[key]
                assert job.service == service and job.notification_count == 3
                assert job.alert_status == "resolved"
                assert canonical_alert_timestamp(job.resolved_at.isoformat()) == end
                assert job.status == "completed" and job.attempt_count == 1
                assert job.model_calls == job.metered_calls == 0
                assert len(job.execution_history) == 1
                attempt = job.execution_history[0]
                assert attempt["status"] == "completed"
                assert attempt["parent"] == span_id(key, f"outbox:{events[key]}")
            return {
                "reports": len(reports),
                "published": len(outbox),
                "model_calls": sum(j.model_calls for j in jobs),
            }
    finally:
        await database_manager.close()


def main(root: Path):
    isolate_replay()
    sys.path.insert(0, str(root))
    from app.evaluation.signal_sources import frozen_history, packed, sha
    from app.workers import queue_bootstrap

    print("bootstrap", flush=True)
    queue_bootstrap.main()
    print("migrate fresh database and check schema", flush=True)
    _migrate(root)
    print("ingest and publish", flush=True)
    expected, notifications, early, reclaimed = asyncio.run(_seed())
    print("consume", flush=True)
    counts = _consume(expected)
    print("check storage", flush=True)
    report = {
        "schema": "public-delivery-v1",
        "scope": "public",
        "production_eligible": False,
        "workflow": "offline-fixture",
        "projection_sha256": sha(packed(frozen_history())),
        "recovery_first": early,
        "cycles": len(expected),
        "notifications": notifications,
        "reclaimed": reclaimed,
        "routes": dict(Counter(item[2] for item in expected.values())),
        **counts,
        **asyncio.run(_verify(expected)),
    }
    report["digest"] = sha(packed(report))
    Path("delivery.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    try:
        # The release check supplies the freshly packaged tree and its own interpreter.
        main(
            Path(sys.argv[1]).resolve()
            if len(sys.argv) == 2
            else Path(__file__).resolve().parents[1]
        )
    except Exception as exc:
        # No raw provider, database or broker exceptions cross the boundary.
        print(
            type(exc).__name__,
            [
                (Path(frame.filename).name, frame.lineno)
                for frame in traceback.extract_tb(exc.__traceback__)[-8:]
            ],
            flush=True,
        )
        sys.exit(1)
