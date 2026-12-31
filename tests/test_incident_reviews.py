"""The same publication contract against SQLite and an opt-in isolated PostgreSQL."""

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
from pydantic import ValidationError
from sqlalchemy import create_engine, delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app.api import reviews
from app.config import config
from app.core.auth import ApiKeyMiddleware
from app.db.models import DiagnosisEvidence, DiagnosisJob, DiagnosisReport, IncidentReview
from app.services.auth_service import SessionPrincipal, auth_service
from app.services.diagnosis_insights import summarize
from app.services.incident_reviews import ReviewCommand, grade, observation

BODY = {
    "finding": "confirmed",
    "service": "orders",
    "fault_type": "pool",
    "impact": "写入延迟",
    "cause": "连接池耗尽",
    "resolution": "调整并发",
}
COMMAND = {"version": 0, "attempt": 1, "publish": True, "content": BODY}


def job(identity, service, **kwargs):
    now = datetime.now(UTC) - timedelta(minutes=15)
    return DiagnosisJob(
        diagnosis_id=identity,
        event_key=identity,
        service=service,
        attempt_count=1,
        created_at=now,
        started_at=now + timedelta(seconds=10),
        completed_at=now + timedelta(seconds=45),
        trigger=kwargs.pop("trigger", "alertmanager"),
        alert_payload=kwargs.pop("alert", {}),
        status="completed",
        alert_status="firing",
        model_calls=2,
        metered_calls=2,
        input_tokens=1000,
        output_tokens=100,
        **kwargs,
    )


@pytest.fixture(params=["sqlite", "postgres"])
async def browser(monkeypatch, request):
    ident = uuid4().hex
    if request.param == "postgres":
        url = os.environ.get("TEST_DATABASE_URL")
        if not url:
            pytest.skip("requires migrated TEST_DATABASE_URL")
        engine = create_async_engine(url)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
    else:
        engine = create_engine("sqlite://")
        for model in (DiagnosisJob, DiagnosisReport, IncidentReview, DiagnosisEvidence):
            model.__table__.create(engine)

        @asynccontextmanager
        async def sessions():
            with Session(engine) as session, session.begin():
                yield SimpleNamespace(
                    get_bind=session.get_bind,
                    add_all=session.add_all,
                    flush=AsyncMock(wraps=session.flush),
                    **{
                        name: AsyncMock(wraps=getattr(session, name))
                        for name in ("get", "scalar", "scalars", "execute")
                    },
                )

        sessions.begin = sessions

    async def user(token):
        if not token:
            return None
        return SessionPrincipal(
            42,
            "shift",
            "张工",
            token,
            datetime.now(UTC) + timedelta(hours=1),
            auth_service.hash_secret("csrf"),
        )

    monkeypatch.setattr(auth_service, "get_principal", user)
    monkeypatch.setattr(reviews, "database_manager", SimpleNamespace(session_factory=sessions))
    for key, value in {
        "auth_enabled": True,
        "web_login_enabled": True,
        "team_isolation_enabled": False,
        "api_key": "test",
        "diagnosis_input_cny_per_million": 5.0,
        "diagnosis_output_cny_per_million": 10.0,
    }.items():
        monkeypatch.setattr(config, key, value)
    app = FastAPI()
    app.add_middleware(ApiKeyMiddleware)
    app.include_router(reviews.router, prefix="/api")
    async with sessions.begin() as db:
        db.add_all(
            [
                job(ident, ident),
                job("p" + ident, ident, trigger="manual", alert={"owner": "user:26"}),
            ]
        )
        await db.flush()
        db.add_all(
            [
                DiagnosisReport(
                    diagnosis_id=ident,
                    content="private raw output",
                    structured_result={
                        "outcome": "diagnosed",
                        "diagnosis_complete": True,
                        "root_cause_service": "orders",
                        "fault_type": "pool",
                    },
                )
            ]
        )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver/api/aiops/",
            cookies={config.session_cookie_name: "operator", config.csrf_cookie_name: "csrf"},
            headers={"X-CSRF-Token": "csrf"},
        ) as client:
            yield client, sessions, ident, f"jobs/{ident}/review", request.param
    finally:
        if request.param == "postgres":
            async with sessions.begin() as db:
                await db.execute(delete(DiagnosisJob).where(DiagnosisJob.service == ident))
            await engine.dispose()
        else:
            engine.dispose()


async def test_review_snapshot_corrections_draft_and_replay(browser):
    client, sessions, ident, path, dialect = browser
    response = await client.get(path)
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["version"] == 0
    assert "private raw output" not in response.text
    assert (await client.get("reviews?service=" + ident)).json()["total"] == 1
    assert (await client.get(f"jobs/p{ident}/review")).status_code == 403
    if dialect == "postgres":
        responses = await asyncio.gather(*[client.post(path, json=COMMAND) for _ in range(2)])
        assert sorted(r.status_code for r in responses) == [201, 409]
    else:
        assert (await client.post(path, json=COMMAND)).status_code == 201
    assert (await client.post(path, json=COMMAND)).status_code == 409
    assert (
        await client.post(path, json={**COMMAND, "version": 1, "publish": False})
    ).status_code == 201
    assert (await client.get("reviews?state=scored&service=" + ident)).json()["items"][0][
        "published_version"
    ] == 1
    response = (await client.get("insights?service=" + ident)).json()
    assert response["n"] == 1 and response["counts"]["exact"] == 1
    assert response["cost"]["observed_cny"] == 0.006
    assert response["latencies"]["queue"]["p95"] == 10
    assert response["counts"]["baseline_hit"] == 0
    for state in ["wrong", "missed", "unpublished"]:
        assert (await client.get(f"reviews?service={ident}&state={state}")).json()["total"] == 0
    assert (
        await client.post(
            path, json={**COMMAND, "version": 2, "content": {**BODY, "service": "other"}}
        )
    ).status_code == 201
    assert (await client.get("insights?service=" + ident)).json()["counts"]["wrong"] == 1
    for state in ["wrong", "missed"]:
        assert (await client.get(f"reviews?service={ident}&state={state}")).json()["total"] == 1
    assert (await client.get(path + "?version=1")).json()["snapshot"]["grade"]["exact"]
    async with sessions.begin() as db:
        row = await db.get(DiagnosisJob, ident)
        row.attempt_count += 1
    assert (await client.get("insights?service=" + ident)).json()["counts"]["published"] == 0
    current = (await client.get(path)).json()
    assert not current["selected"] and current["version"] == 3
    assert (await client.post(path, json={**COMMAND, "version": 3})).status_code == 409


async def test_review_no_echo_and_auth(browser):
    client, sessions, ident, path, _ = browser
    bad = await client.post(path, json={**COMMAND, "content": {"impact": "unredacted payload"}})
    assert bad.status_code == 422 and "unredacted payload" not in bad.text
    assert (
        await client.post(path, json=COMMAND, headers={"X-CSRF-Token": "wrong"})
    ).status_code == 403
    client.cookies.set(config.session_cookie_name, "viewer")
    assert not (await client.get(path)).json()["can_edit"]
    assert (await client.post(path, json=COMMAND)).status_code == 403
    async with sessions() as db:
        assert (
            await db.scalar(select(IncidentReview).where(IncidentReview.diagnosis_id == ident))
        ) is None


@pytest.mark.parametrize(
    "finding,wrong", [("false_alarm", True), ("unknown", None), ("confirmed", False)]
)
def test_denominator_and_scope(finding, wrong):
    snapshot = {
        "status": "completed",
        "complete": True,
        "outcome": "diagnosed",
        "prediction": "orders",
        "fault": "pool",
        "candidates": [],
        "trigger": "manual",
        "service": "manual",
    }
    result = grade(snapshot, {**BODY, "finding": finding})
    assert result["wrong"] == wrong and result["baseline_hit"] is None
    assert grade({**snapshot, "status": "failed"}, BODY)["exact"] is False
    assert grade({**snapshot, "outcome": "insufficient_evidence"}, BODY)["issued"] is False
    assert grade({**snapshot, "complete": False}, BODY)["issued"] is False
    assert summarize([])["cost"]["observed_cny"] is None


def test_evidence_record_only_exposes_bounded_facts():
    row = SimpleNamespace(
        source="tool",
        evidence_type="metric",
        collected_at=datetime.now(UTC),
        payload={
            "success": True,
            "query": {"service_name": "orders", "prompt": "secret facts"},
            "result": {"success": True, "data_points": [{"timestamp": 123, "value": "0.75"}]},
        },
    )
    observed = observation(row)
    assert observed["state"] == "observed" and observed["range"] == [0.75, 0.75]
    assert "secret facts" not in str(observed)
    row.payload["result"] = {"data_status": "no_traffic"}
    assert observation(row)["state"] == "missing"
    row.payload["result"] = {"data_status": "query_failed"}
    assert observation(row)["state"] == "failed"
    row.payload["result"] = {"is_demo": True}
    assert observation(row)["state"] == "demo"


def test_invalid_followup_dates_unknown_labels_and_redaction():
    with pytest.raises(ValidationError):
        ReviewCommand.model_validate({**COMMAND, "content": {**BODY, "service": "unknown"}})
    with pytest.raises(ValidationError):
        ReviewCommand.model_validate(
            {
                **COMMAND,
                "content": {
                    **BODY,
                    "actions": [{"task": "扩容", "owner": "张工", "due": "2026-02-30"}],
                },
            }
        )
    clean = ReviewCommand.model_validate(
        {**COMMAND, "content": {**BODY, "impact": "password=unsafe-string-123"}}
    )
    assert "unsafe-string-123" not in clean.content.impact
