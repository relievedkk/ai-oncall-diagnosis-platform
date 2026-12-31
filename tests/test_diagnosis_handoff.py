"""Handoff behavior without external services, plus a PostgreSQL contention test."""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app.api import handoff
from app.config import config
from app.core.auth import ApiKeyMiddleware
from app.db.models import DiagnosisHandoffEvent, DiagnosisJob
from app.services.auth_service import SessionPrincipal, auth_service
from app.services.diagnosis_handoff import HandoffCommand, HandoffConflict, append_handoff

URL = "/api/aiops/jobs/alert/handoff"


def _job(identity, trigger="alertmanager", owner=None):
    return DiagnosisJob(
        diagnosis_id=identity,
        event_key=identity,
        trigger=trigger,
        status="completed",
        alert_status="firing",
        service="payments",
        alert_payload={} if owner is None else {"owner": owner},
    )


def _principal(uid):
    return SessionPrincipal(
        user_id=uid,
        username=f"user-{uid}",
        display_name=f"值班员{uid}",
        role={3: "admin", 4: "viewer"}.get(uid, "operator"),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        csrf_hash=auth_service.hash_secret("csrf-test"),
    )


@pytest.fixture
async def browser(monkeypatch):
    # Exercise SQLAlchemy and the API middleware with real transactions in a private SQLite DB.
    engine = create_engine("sqlite://")
    DiagnosisJob.__table__.create(engine)
    DiagnosisHandoffEvent.__table__.create(engine)
    with Session(engine) as session, session.begin():
        session.add_all(
            [_job("alert"), _job("private", "manual", "user:1"), _job("legacy", "manual")]
        )

    @asynccontextmanager
    async def sessions():
        with Session(engine) as session, session.begin():
            yield SimpleNamespace(
                get=AsyncMock(wraps=session.get),
                scalar=AsyncMock(wraps=session.scalar),
                scalars=AsyncMock(wraps=session.scalars),
            )

    async def get_principal(token):
        return _principal(int(token)) if token in {"1", "2", "3", "4"} else None

    sessions.begin = sessions
    monkeypatch.setattr(handoff, "database_manager", SimpleNamespace(session_factory=sessions))
    monkeypatch.setattr(auth_service, "get_principal", get_principal)
    monkeypatch.setattr(config, "auth_enabled", True)
    monkeypatch.setattr(config, "web_login_enabled", True)
    monkeypatch.setattr(config, "api_key", "handoff-test-machine")
    app = FastAPI()
    app.add_middleware(ApiKeyMiddleware)
    app.include_router(handoff.router, prefix="/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
        cookies={config.session_cookie_name: "1", config.csrf_cookie_name: "csrf-test"},
        headers={"X-CSRF-Token": "csrf-test"},
    ) as client:
        yield client, engine
    engine.dispose()


async def test_handoff_versions_and_audit_survive_new_sessions(browser):
    client, engine = browser
    empty = (await client.get(URL)).json()
    assert (empty["version"], empty["status"], empty["events"]) == (0, "pending", [])
    assert empty["allowed_actions"] == ["claim", "note"]

    for version, action in enumerate(["claim", "follow", "review", "release"]):
        response = await client.post(URL, json={"version": version, "action": action})
        assert response.status_code == 200
        assert response.json()["version"] == version + 1
    snapshot = (await client.get(URL)).json()
    assert snapshot["status"] == "reviewed" and snapshot["assignee_id"] is None
    assert [item["action"] for item in snapshot["events"]] == [
        "release",
        "review",
        "follow",
        "claim",
    ]
    assert all(item["actor_id"] == 1 and item["created_at"] for item in snapshot["events"])
    older = (await client.get(URL, params={"before_version": 3})).json()
    assert older["version"] == 4 and [item["version"] for item in older["events"]] == [2, 1]
    with Session(engine) as session:
        job = session.get(DiagnosisJob, "alert")
        assert (job.status, job.alert_status) == ("completed", "firing")


async def test_handoff_refuses_stale_updates_and_other_operators_edits(browser):
    client, engine = browser
    claim = {"action": "claim", "version": 0}
    assert (await client.post(URL, json=claim)).status_code == 200
    client.cookies.set(config.session_cookie_name, "2")
    assert (await client.post(URL, json=claim)).status_code == 409
    assert (await client.post(URL, json={**claim, "version": 1})).status_code == 409
    for action in ["review", "release", "follow"]:
        assert (await client.post(URL, json={"action": action, "version": 1})).status_code == 403
    note = {"action": "note", "version": 1, "note": "  确认指标 token=sample-secret  "}
    response = await client.post(URL, json=note)
    assert response.status_code == 200
    assert response.json()["allowed_actions"] == ["note"]
    assert "sample-secret" not in response.text
    with Session(engine) as session:
        event = session.get(DiagnosisHandoffEvent, ("alert", 2))
        assert event.note == "确认指标 token=[REDACTED]"
        assert (event.actor_id, event.assignee_id) == (2, 1)
    client.cookies.set(config.session_cookie_name, "3")
    release = await client.post(URL, json={"action": "release", "version": 2})
    assert release.json()["assignee_id"] is None and release.json()["events"][0]["actor_id"] == 3


async def test_handoff_uses_job_visibility_session_and_csrf(browser):
    client, _ = browser
    private = URL.replace("alert", "private")
    legacy = URL.replace("alert", "legacy")
    claim = {"action": "claim", "version": 0}
    assert (await client.get(URL.replace("alert", "missing"))).status_code == 404
    assert (await client.get(private)).status_code == 200
    assert (await client.get(legacy)).status_code == 403
    assert (await client.post(private, json=claim, headers={"X-CSRF-Token": ""})).status_code == 403
    machine = {"X-API-Key": config.api_key}
    assert (await client.get(URL, headers=machine)).json()["allowed_actions"] == []
    assert (await client.post(URL, json=claim, headers=machine)).status_code == 401
    for other in ("2", "3"):
        client.cookies.set(config.session_cookie_name, other)
        assert (await client.get(private)).status_code == 403
        assert (await client.post(private, json=claim)).status_code == 403
    assert (await client.get(legacy)).status_code == 200
    client.cookies.clear()
    assert (await client.get(URL)).status_code == 401


async def test_viewer_can_only_read_visible_handoffs(browser):
    client, _ = browser
    client.cookies.set(config.session_cookie_name, "4")
    assert (await client.get(URL)).json()["allowed_actions"] == []
    for action in ("claim", "note", "follow", "review", "release"):
        payload = {"action": action, "version": 0}
        if action == "note":
            payload["note"] = "观察记录"
        assert (await client.post(URL, json=payload)).status_code == 403
    assert (await client.get(URL)).json()["version"] == 0


@pytest.mark.parametrize(
    "invalid",
    [
        {"note": " "},
        {"note": "a\x00b"},
        {"note": "secret-test" * 100},
        {"note": "secret-test", "action": "claim"},
        {"note": "secret-test", "actor_id": 4},
        {"note": "secret-test", "version": False},
    ],
)
async def test_invalid_notes_are_neither_echoed_nor_persisted(browser, invalid):
    client, _ = browser
    response = await client.post(URL, json={"action": "note", "version": 0, **invalid})
    assert response.status_code == 422 and "secret-test" not in response.text
    assert (await client.get(URL)).json()["version"] == 0


async def test_both_operators_read_version_zero_before_either_writes(browser):
    client, _ = browser
    ready = asyncio.Barrier(2)

    async def claim(uid):
        async with handoff.database_manager.session_factory.begin() as session:
            scalar = session.scalar

            async def pause_after_read(statement):
                value = await scalar(statement)
                if statement.is_select:
                    await ready.wait()
                return value

            session.scalar = pause_after_read
            await append_handoff(
                session, "alert", _principal(uid), HandoffCommand(version=0, action="claim")
            )

    async with asyncio.timeout(5):
        attempts = await asyncio.gather(claim(1), claim(2), return_exceptions=True)
    assert attempts.count(None) == 1
    assert sum(isinstance(attempt, HandoffConflict) for attempt in attempts) == 1
    snapshot = (await client.get(URL)).json()
    assert snapshot["version"] == 1
    assert snapshot["assignee_id"] == snapshot["events"][0]["actor_id"]


@pytest.mark.integration
async def test_two_postgres_claims_append_exactly_one_event():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Requires explicit disposable TEST_DATABASE_URL")
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    identity = "handoff-" + uuid4().hex

    async def claim(uid):
        try:
            async with sessions.begin() as session:
                await append_handoff(
                    session, identity, _principal(uid), HandoffCommand(version=0, action="claim")
                )
        except HandoffConflict:
            return False
        return True

    try:
        async with sessions.begin() as session:
            session.add(_job(identity))
        assert sorted(await asyncio.gather(claim(1), claim(2))) == [False, True]
        async with sessions() as session:
            events = await session.scalars(
                select(DiagnosisHandoffEvent).where(DiagnosisHandoffEvent.diagnosis_id == identity)
            )
            event = events.one()
            assert event.version == 1 and event.assignee_id == event.actor_id
    finally:
        async with sessions.begin() as session:
            await session.execute(delete(DiagnosisJob).where(DiagnosisJob.diagnosis_id == identity))
        await engine.dispose()
