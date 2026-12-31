"""Exercise visibility and actual SQL projection, independent of model providers."""

import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, delete, event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app.api import aiops, alerts
from app.config import config
from app.db.models import (
    DiagnosisEvidence,
    DiagnosisHandoffEvent,
    DiagnosisJob,
    DiagnosisReport,
    DiagnosisStep,
)
from app.repositories.diagnosis import InMemoryDiagnosisRepository, SQLAlchemyDiagnosisRepository
from app.services.alert_diagnosis_service import AlertDiagnosisService
from app.services.diagnosis_workspace import _activity_counts, _activity_window

JOBS = "/api/aiops/jobs"
WORKSPACE = "/api/aiops/workspace"


def _client(repository, monkeypatch):
    service = AlertDiagnosisService(repository, inline_worker=False)
    monkeypatch.setattr(aiops, "alert_diagnosis_service", service)
    monkeypatch.setattr(alerts, "alert_diagnosis_service", service)
    monkeypatch.setattr(config, "auth_enabled", True)
    app = FastAPI()

    @app.middleware("http")
    async def identity(request, call_next):
        user = request.headers.get("user", "1")
        if user.isdigit():
            request.state.principal = SimpleNamespace(
                user_id=int(user), role="admin" if user == "3" else "operator"
            )
            request.state.auth_kind = "session"
        elif user == "machine":
            request.state.auth_kind = "api_key"
        return await call_next(request)

    app.include_router(alerts.router, prefix="/api")
    app.include_router(aiops.router, prefix="/api")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test")


def _jobs(prefix=""):
    now = datetime.now(UTC)
    return [
        DiagnosisJob(
            diagnosis_id=prefix + ident,
            event_key=prefix + ident,
            created_at=now - timedelta(minutes=age),
            service=service,
            trigger="manual" if owner is not None else "alertmanager",
            alert_payload={"owner": owner} if owner else {},
            status=status,
            alert_status="not_applicable" if owner is not None else "firing",
            alert_name="高延迟" if owner is None else "ManualDiagnosis",
            severity="Critical" if owner is None else None,
        )
        for ident, service, owner, status, age in [
            ("other", "isolated", "user:2", "failed", 1),
            ("legacy", "historical", "", "interrupted", 2),
            ("my-job", "manual", "user:1", "queued", 3),
            ("alert", "Orders_API", None, "completed", 4),
            ("old", "OrdersXAPI", None, "retrying", 3600),
        ]
    ]


def _records(prefix=""):
    alert = prefix + "alert"
    return [
        DiagnosisReport(
            diagnosis_id=alert,
            content="完整版报告",
            structured_result={
                "outcome": "insufficient_evidence",
                "summary": "诊断摘要" * 100,
                "diagnosis_complete": False,
                "observations": [{"text": "证据正文"}],
            },
        ),
        *[
            DiagnosisHandoffEvent(
                diagnosis_id=alert,
                actor_id=1,
                actor_name="值班员",
                assignee_id=1,
                assignee_name="值班员",
                action=action,
                status=status,
                version=version,
            )
            for version, action, status in [(1, "claim", "pending"), (2, "follow", "following")]
        ],
    ]


@pytest.fixture
async def api(monkeypatch):
    engine = create_engine("sqlite://")
    for model in (
        DiagnosisJob,
        DiagnosisHandoffEvent,
        DiagnosisReport,
        DiagnosisStep,
        DiagnosisEvidence,
    ):
        model.__table__.create(engine)
    with Session(engine) as session, session.begin():
        session.add_all(_jobs() + _records())
    sql = []

    @event.listens_for(engine, "before_cursor_execute")
    def collect(conn, cursor, statement, parameters, context, executemany):
        sql.append(statement.lower())

    @asynccontextmanager
    async def sessions():
        with Session(engine) as session:
            yield SimpleNamespace(
                execute=AsyncMock(wraps=session.execute),
                scalar=AsyncMock(wraps=session.scalar),
                get_bind=session.get_bind,
            )

    async with _client(SQLAlchemyDiagnosisRepository(sessions), monkeypatch) as client:
        yield client, sql
    engine.dispose()


async def test_visibility_precedes_counts_and_pagination(api):
    client, sql = api
    response = await client.get(WORKSPACE, params={"limit": 1, "offset": 1})
    assert response.headers["cache-control"] == "no-store"
    page = response.json()
    assert page["total"] == 3
    assert page["status_counts"] == {"queued": 1, "completed": 1, "retrying": 1}
    (job,) = page["jobs"]
    assert job["diagnosis_id"] == "alert"
    assert job["handoff_version"] == 2 and job["handoff_status"] == "following"
    assert job["assignee_id"] == 1 and job["assignee_name"] == "值班员"
    assert job["diagnosis_result"]["outcome"] == "insufficient_evidence"
    assert job["diagnosis_result"]["diagnosis_complete"] is False
    assert len(job["diagnosis_result"]["summary"]) == 240
    assert not {"alert", "evidence", "steps", "report", "events"}.intersection(job)
    assert "证据正文" not in response.text
    assert len(sql) == 2 and "group by" in sql[0]
    assert all(
        "diagnosis_evidence" not in query and "diagnosis_reports.content" not in query
        for query in sql
    )
    assert ((await client.get(WORKSPACE, params={"q": "isolated"})).json()["status_counts"]) == {}
    (old,) = (await client.get(JOBS, params={"limit": 1})).json()["jobs"]
    assert old["diagnosis_id"] == "my-job" and "diagnosis_result" not in old
    detail = (await client.get(f"{JOBS}/alert")).json()
    assert detail["report"] == "完整版报告" and detail["steps"] == detail["evidence"] == []
    assert detail["diagnosis_result"]["observations"][0]["text"] == "证据正文"


@pytest.mark.parametrize(
    ("params", "ids"),
    [
        ({"q": "orders_"}, ["alert"]),
        ({"q": "%"}, []),
        ({"q": "高延迟", "severity": "critical", "period": "24h"}, ["alert"]),
        ({"q": "MY-job", "trigger": "manual", "severity": "none"}, ["my-job"]),
        ({"trigger": "alertmanager", "period": "7d"}, ["alert", "old"]),
        ({"review": "pending"}, ["my-job", "old"]),
        ({"review": "following"}, ["alert"]),
        ({"review": "reviewed"}, []),
        ({"review": "mine"}, ["alert"]),
    ],
)
async def test_filters(api, params, ids):
    client, _ = api
    page = (await client.get(WORKSPACE, params=params)).json()
    assert [j["diagnosis_id"] for j in page["jobs"]] == ids
    assert page["total"] == sum(page["status_counts"].values()) == len(ids)


async def test_status_facets_keep_other_filters_and_empty_page(api):
    client, _ = api
    params = {"status": "running,retrying", "trigger": "alertmanager", "offset": 3}
    page = (await client.get(WORKSPACE, params=params)).json()
    assert page["total"] == 1 and page["jobs"] == []
    assert page["status_counts"] == {"completed": 1, "retrying": 1}
    for invalid in (
        {"limit": 101},
        {"status": "running,nope"},
        {"review": "?"},
        {"period": "10y"},
        {"alert_status": "unknown"},
        {"q": "\x00"},
    ):
        assert (await client.get(WORKSPACE, params=invalid)).status_code == 422


@pytest.mark.parametrize(
    ("period", "size", "step"),
    [
        ("1h", 30, 120),
        ("24h", 24, 3600),
        ("7d", 28, 21600),
        ("30d", 30, 86400),
        ("90d", 30, 259200),
    ],
)
async def test_activity_uses_visible_facets_before_pagination(api, period, size, step):
    client, sql = api
    params = {"period": period, "activity": True, "status": "queued", "limit": 1}
    page = (await client.get(WORKSPACE, params=params)).json()
    assert len(sql) == 2 and "group by" in sql[0]
    assert page["total"] == 1
    activity = page["activity"]
    assert len(activity["bins"]) == size and activity["interval_seconds"] == step
    assert datetime.fromisoformat(activity["started_at"]).tzinfo == UTC
    counts = page["status_counts"]
    assert set(counts) <= {"queued", "completed", "retrying"}
    assert sum(counts.values()) == (2 if period in ("1h", "24h") else 3)
    for status in counts:
        assert sum(part.get(status, 0) for part in activity["bins"]) == counts[status]
    assert sum(sum(part.values()) for part in activity["bins"]) == sum(counts.values())


async def test_activity_filters_and_empty_ranges(api):
    client, _ = api
    assert "activity" not in (await client.get(WORKSPACE)).json()
    for state, count in (("firing", 2), ("resolved", 0), ("not_applicable", 1)):
        params = {"activity": True, "period": "all", "alert_status": state}
        page = (await client.get(WORKSPACE, params=params)).json()
        assert all(job["alert_status"] == state for job in page["jobs"])
        assert (
            sum(sum(part.values()) for part in page["activity"]["bins"]) == page["total"] == count
        )
    page = (await client.get(WORKSPACE, params={"activity": True, "review": "mine"})).json()
    assert [part for part in page["activity"]["bins"] if part] == [{"completed": 1}]


def test_activity_window_clamps_clock_skew_without_losing_records():
    now = datetime(2026, 9, 3, 8, tzinfo=UTC)
    earliest = now - timedelta(days=63, minutes=1)
    window = _activity_window("all", now, earliest)
    start, step, size = window
    assert start <= earliest and step % 86400 == 0 and size == 30
    assert start + timedelta(seconds=step * size) == now
    counts, chart = _activity_counts(
        window, [("failed", 3, -1), ("completed", 5, size), ("completed", 1, 0)]
    )
    assert counts == {"failed": 3, "completed": 6}
    assert chart["bins"][0] == {"failed": 3, "completed": 1}
    assert chart["bins"][-1] == {"completed": 5}


async def test_same_policy_on_list_detail_and_stream(api):
    client, _ = api
    for user, expected in [
        ("1", {"my-job", "alert", "old"}),
        ("2", {"other", "alert", "old"}),
        ("3", {"legacy", "alert", "old"}),
        ("machine", {"legacy", "alert", "old"}),
    ]:
        headers = {"user": user}
        for path in (JOBS, WORKSPACE):
            page = (await client.get(path, headers=headers)).json()
            assert {j["diagnosis_id"] for j in page["jobs"]} == expected
        for name in ("other", "legacy", "my-job"):
            path = f"{JOBS}/{name}"
            assert (await client.get(path, headers=headers)).status_code == (
                200 if name in expected else 403
            )
            if name not in expected:
                assert (await client.get(path + "/events", headers=headers)).status_code == 403
        if user != "1":
            assert (await client.get(WORKSPACE, params={"review": "mine"}, headers=headers)).json()[
                "total"
            ] == 0
    assert (await client.get(f"{JOBS}/missing")).status_code == 404
    assert (await client.get(WORKSPACE, headers={"user": "anonymous"})).status_code == 401


async def test_legacy_stream_creation_preserves_local_owner(monkeypatch):
    repository = InMemoryDiagnosisRepository()
    async with _client(repository, monkeypatch) as client:
        monkeypatch.setattr(config, "auth_enabled", False)

        async def terminal(diagnosis_id):
            yield {"type": "complete", "diagnosis_id": diagnosis_id}

        monkeypatch.setattr(aiops.alert_diagnosis_service, "stream_job", terminal)
        local = {"user": "local"}
        assert (await client.post("/api/aiops", headers=local, json={})).status_code == 200
        (job,) = (await client.get(WORKSPACE, headers=local)).json()["jobs"]
        params = {"activity": True, "period": "1h"}
        chart = (await client.get(WORKSPACE, headers=local, params=params)).json()["activity"]
        assert sum(sum(part.values()) for part in chart["bins"]) == 1
        private = (await client.get(WORKSPACE, params=params)).json()["activity"]
        assert not any(private["bins"])
        assert job["diagnosis_result"] is None
        assert (await client.get(f"{JOBS}/{job['diagnosis_id']}")).status_code == 403
        assert (await client.get(JOBS)).json()["jobs"] == []


@pytest.mark.integration
async def test_postgres_workspace_json_visibility_and_latest_assignment(monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not configured")
    prefix = uuid4().hex
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    jobs = _jobs(prefix)
    try:
        async with sessions.begin() as session:
            session.add_all(jobs)
            await session.flush()
            session.add_all(_records(prefix))
        async with _client(SQLAlchemyDiagnosisRepository(sessions), monkeypatch) as client:
            params = {"q": prefix}
            page = (await client.get(WORKSPACE, params=params)).json()
            assert page["status_counts"] == {"completed": 1, "queued": 1, "retrying": 1}
            params.update(activity=True, period="7d", alert_status="firing")
            entries = (await client.get(WORKSPACE, params=params)).json()["activity"]["bins"]
            assert entries[-1] == {"completed": 1} and entries[-11] == {"retrying": 1}
            params["period"] = "all"
            params["review"] = "mine"
            (row,) = (await client.get(WORKSPACE, params=params)).json()["jobs"]
            assert row["diagnosis_result"]["outcome"] == "insufficient_evidence"
            assert row["handoff_version"] == 2
    finally:
        async with sessions.begin() as session:
            await session.execute(
                delete(DiagnosisJob).where(
                    DiagnosisJob.diagnosis_id.in_([job.diagnosis_id for job in jobs])
                )
            )
        await engine.dispose()
