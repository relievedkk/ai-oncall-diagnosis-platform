"""Source-bound intake through the real middleware, service and both stores."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import alerts, business_sources as api
from app.config import config
from app.core.auth import ApiKeyMiddleware
from app.db.models import DiagnosisJob, OutboxEvent
from app.repositories.diagnosis import InMemoryDiagnosisRepository, SQLAlchemyDiagnosisRepository
from app.services.alert_diagnosis_service import AlertDiagnosisService
from app.services.auth_service import SessionPrincipal, auth_service
from app.services.business_sources import Directory, decode, load_sources, match, parse_webhook
from app.services.catalog_schema import load_catalog
from app.services.service_catalog import ServiceCatalog

CATALOG = Path("config/service_catalog.example.json")
SOURCE = "production-commerce"
ALT = "staging-commerce"
PATH = "/api/alerts/sources/"
ADMIN = "/api/aiops/sources"
TOKEN = "A" * 48
OTHER = "B" * 48


def alert(*, resolved=False, **labels):
    return {
        "status": "resolved" if resolved else "firing",
        "labels": {
            "service": "checkout-api",
            "alertname": "CheckoutHighP95",
            "severity": "warning",
            **labels,
        },
        "annotations": {
            "summary": "API latency high",
            "password": "private-value",
            "description": TOKEN,
        },
        "startsAt": "2026-12-27T01:02:03+00:00",
        "endsAt": "2026-12-27T02:00:03Z" if resolved else "",
        "fingerprint": "sample",
    }


def headers(key=TOKEN):
    return {"Authorization": "Bearer " + key}


@pytest.fixture
async def source_client(tmp_path, monkeypatch):
    path = tmp_path / "sources.json"
    a = tmp_path / "a.key"
    b = tmp_path / "b.key"
    a.write_text(TOKEN + "\n", encoding="ascii")
    b.write_text(OTHER, encoding="ascii")

    def write(mode="live", keys=None, other=ALT):
        source = {
            "environment": "production",
            "mode": mode,
            "token_files": keys or [str(a)],
            "services": ["checkout"],
        }
        alt = {
            **source,
            "mode": "live",
            "environment": other.split("-")[0],
            "token_files": [str(b)],
        }
        path.write_text(json.dumps({"sources": {SOURCE: source, other: alt}}), encoding="utf8")

    write()

    async def principal(value):
        if value not in ("admin", "operator"):
            return None
        return SessionPrincipal(
            5,
            "staff",
            "Duty",
            value,
            datetime.now(UTC) + timedelta(hours=1),
            auth_service.hash_secret("csrf"),
        )

    for key, value in {
        "api_key": "X" * 40,
        "auth_enabled": True,
        "web_login_enabled": True,
        "alertmanager_webhook_token": "Y" * 40,
        "business_sources_path": str(path),
        "team_isolation_enabled": False,
    }.items():
        monkeypatch.setattr(config, key, value)
    monkeypatch.setattr(auth_service, "get_principal", principal)
    monkeypatch.setattr(api, "service_catalog", ServiceCatalog(str(CATALOG)))
    service = AlertDiagnosisService(InMemoryDiagnosisRepository(), inline_worker=False)
    monkeypatch.setattr(api, "alert_diagnosis_service", service)
    monkeypatch.setattr(alerts, "alert_diagnosis_service", service)
    app = FastAPI()
    app.add_middleware(ApiKeyMiddleware)
    app.include_router(api.router, prefix="/api")
    app.include_router(alerts.router, prefix="/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield SimpleNamespace(
            client=client, path=path, write=write, repo=service.repository, a=a, b=b
        )


@pytest.mark.parametrize(
    "spec",
    [
        {"environment": "staging"},
        {"token": "plaintext"},
        {"mode": "active"},
        {"services": []},
        {"services": ["orders", "orders"]},
        {"services": ["manual"]},
    ],
)
def test_invalid_source_configuration(spec):
    with pytest.raises(ValueError):
        Directory.model_validate(
            {"sources": {SOURCE: {"environment": "production", "services": ["orders"], **spec}}}
        )


def test_example_source_mapping():
    routes = load_sources(
        Path("config/business_sources.example.json"), load_catalog(CATALOG), check_tokens=False
    )
    assert not routes[ALT].issues
    assert match(routes[ALT], parse_webhook({"alerts": [alert()]}))["valid"]
    with pytest.raises(ValueError):
        decode(b'{"environment":"staging","environment":"production"}')


async def test_disabled_registry_and_shadow_are_zero_write(source_client, monkeypatch):
    f = source_client
    f.write(mode="shadow")
    result = await f.client.post(
        PATH + SOURCE, headers=headers(), json={"alerts": [alert(), alert(resolved=True)]}
    )
    assert result.status_code == 202 and result.json()["diagnosis_ids"] == []
    for mode in ("disabled", "invalid"):
        f.write(mode=mode)
        assert (
            await f.client.post(PATH + SOURCE, headers=headers(), json={"alerts": [alert()]})
        ).status_code in {401, 503}
    monkeypatch.setattr(config, "business_sources_path", "")
    assert (
        await f.client.post(PATH + SOURCE, headers=headers(), json={"alerts": [alert()]})
    ).status_code == 401
    assert not f.repo._jobs and not f.repo._outbox


async def test_admin_and_source_credentials_are_distinct(source_client):
    f = source_client
    payload = {"alerts": [alert()]}
    for supplied in (
        {},
        headers(OTHER),
        headers(config.api_key),
        headers(config.alertmanager_webhook_token),
        [("Authorization", "Bearer " + TOKEN)] * 2,
    ):
        r = await f.client.post(PATH + SOURCE, headers=supplied, content=b"not-json")
        assert r.status_code == 401
    preview = f"{ADMIN}/{SOURCE}/preview"
    assert (await f.client.get(ADMIN, headers=headers(config.api_key))).status_code == 403
    f.client.cookies.set(config.session_cookie_name, "operator")
    assert (await f.client.get(ADMIN)).status_code == 403
    f.client.cookies.set(config.session_cookie_name, "admin")
    info = await f.client.get(ADMIN)
    assert info.json()["items"][0]["ready"] and info.headers["cache-control"] == "no-store"
    assert TOKEN not in info.text and str(f.a.name) not in info.text
    assert (await f.client.post(preview, json=payload)).status_code == 403
    f.client.cookies.set(config.csrf_cookie_name, "csrf")
    f.client.headers["X-CSRF-Token"] = "csrf"
    assert (await f.client.post(PATH + SOURCE, json=payload)).status_code == 401
    r = await f.client.post(preview, json=payload)
    assert r.json()["valid"] and r.json()["items"][0]["service"] == "checkout"
    assert TOKEN not in r.text and "private-value" not in r.text
    payload["alerts"][0]["labels"]["service"] = "foreign-service"
    r = await f.client.post(preview, json=payload)
    assert not r.json()["valid"] and "foreign-service" not in r.text
    assert not f.repo._jobs and not f.repo._outbox


@pytest.mark.parametrize(
    "bad",
    [
        alert(service="orders", alertname="OrdersUnavailable"),
        alert(job="orders"),
        alert(app="unknown"),
        alert(alertname="other-rule"),
        alert(environment="staging"),
        alert(env="test"),
        alert(oncall_route="operations"),
        alert(ingest_source="fake"),
        alert(instance="hidden\x00invalid"),
        {**alert(), "startsAt": "invalid-date"},
        {**alert(), "starts_at": "2026-12-27T01:02:03Z"},
    ],
)
async def test_invalid_mixed_batch_no_partial_side_effects(source_client, bad):
    f = source_client
    r = await f.client.post(PATH + SOURCE, headers=headers(), json={"alerts": [alert(), bad]})
    assert r.status_code == 422 and TOKEN not in r.text and "private-value" not in r.text
    assert not f.repo._jobs and not f.repo._outbox


@pytest.mark.parametrize(
    "body,expected",
    [
        (b'{"alerts":[]}', 422),
        (b'{"alerts":{},"alerts":[]}', 422),
        (b'{"alerts":[],"truncatedAlerts":1}', 422),
        (b'{"alerts":NaN}', 422),
        pytest.param(b"x" * 1_048_577, 413, id="oversize"),
    ],
)
async def test_malformed_or_oversized_batch(source_client, body, expected):
    result = await source_client.client.post(
        PATH + SOURCE, headers={**headers(), "Content-Type": "application/json"}, content=body
    )
    assert result.status_code == expected


@pytest.mark.parametrize("changed", [True, False])
async def test_worker_pins_collection_mapping(source_client, monkeypatch, changed):
    from app.services import diagnosis_runner

    f = source_client
    r = await f.client.post(PATH + SOURCE, headers=headers(), json={"alerts": [alert()]})
    ident = r.json()["diagnosis_ids"][0]
    stored = (await f.repo.get_job(ident))["alert"]
    assert len(stored["catalog_binding"]) == 64 and "topic_id" not in str(stored)
    worker = ServiceCatalog(str(CATALOG))
    if changed:
        worker._services["checkout"]["prometheus_job"] = "different-job"
    monkeypatch.setattr(diagnosis_runner, "service_catalog", worker)
    calls = []

    async def fake(prompt, **kwargs):
        calls.append(prompt)
        yield {"type": "complete", "response": "ok"}

    monkeypatch.setattr(diagnosis_runner.aiops_service, "execute", fake)
    runner = diagnosis_runner.DiagnosisRunner(f.repo)
    if changed:
        with pytest.raises(RuntimeError, match="collection mapping"):
            await runner.run(ident, ident, "offline")
        assert not calls
    else:
        assert await runner.run(ident, ident, "offline") == "completed"
        assert len(calls) == 1


async def test_rotation_collisions_and_file_revocation(source_client, tmp_path):
    f = source_client
    new = "R" * 44
    key = tmp_path / "rotated"
    key.write_text(new, encoding="ascii")
    f.write(keys=[str(f.a), str(key)])

    async def post(token):
        return await f.client.post(
            PATH + SOURCE, headers=headers(token), json={"alerts": [alert()]}
        )

    original = await post(TOKEN)
    rotated = await post(new)
    assert original.status_code == rotated.status_code == 202
    assert original.json()["diagnosis_ids"] == rotated.json()["diagnosis_ids"]
    f.write(keys=[str(key)])
    assert (await post(TOKEN)).status_code == 401 and (await post(new)).status_code == 202
    for invalid in (OTHER, "short", config.api_key, config.alertmanager_webhook_token):
        key.write_text(invalid, encoding="ascii")
        assert (await post(invalid)).status_code == 401
    key.unlink()
    assert (await post(new)).status_code == 401


async def test_ingest_clean_scope_and_drain(source_client):
    f = source_client

    def post(item):
        return f.client.post(PATH + SOURCE, headers=headers(), json={"alerts": [item]})

    first = await post(alert())
    ident = first.json()["diagnosis_ids"][0]
    second = await post({**alert(severity="critical"), "startsAt": "2026-12-27T01:02:03Z"})
    assert first.json()["diagnosis_ids"] == second.json()["diagnosis_ids"]
    job = await f.repo.get_job(ident)
    assert job["ingest_source"] == SOURCE and len(job["ingest_revision"]) == 64
    assert job["ingest_environment"] == "production" and job["service"] == "checkout"
    assert job["severity"] == "critical" and job["notification_count"] == 2
    assert TOKEN not in str(job) and "private-value" not in str(job)
    assert len(f.repo._jobs) == len(f.repo._outbox) == 1
    f.write(mode="shadow")
    assert (await post(alert(resolved=True))).status_code == 202
    assert (await f.repo.get_job(ident))["alert_status"] == "firing"
    f.write(mode="drain")
    assert (await post(alert())).status_code == 422
    assert (await post(alert(resolved=True))).status_code == 202
    assert (await f.repo.get_job(ident))["alert_status"] == "resolved"


@pytest.mark.parametrize(
    "store", ["memory", pytest.param("postgres", marks=pytest.mark.integration)]
)
async def test_source_and_legacy_period_isolation(source_client, store, monkeypatch):
    f = source_client
    repo = f.repo
    if store == "postgres":
        url = os.getenv("TEST_DATABASE_URL")
        if not url:
            pytest.skip("requires disposable TEST_DATABASE_URL")
        engine = create_async_engine(url)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        repo = SQLAlchemyDiagnosisRepository(sessions)
        svc = AlertDiagnosisService(repo, inline_worker=False)
        for module in (alerts, api):
            monkeypatch.setattr(module, "alert_diagnosis_service", svc)
    ids = []
    fingerprint = uuid4().hex

    async def post(source, key, *, resolved=False, fp=fingerprint):
        url = PATH + source if source else "/api/alerts/webhook"
        row = {**alert(resolved=resolved), "fingerprint": fp}
        r = await f.client.post(url, headers=headers(key), json={"alerts": [row]})
        assert r.status_code == 202
        return r.json()["diagnosis_ids"]

    try:
        submissions = await asyncio.gather(*(post(SOURCE, TOKEN) for _ in range(5)))
        assert len({item[0] for item in submissions}) == 1
        ids.extend(submissions[0])
        scoped = await repo.get_job(ids[0])
        assert scoped["notification_count"] == 5
        ids.extend(await post(ALT, OTHER))
        # Even submitting an exact stored fingerprint on the legacy entry must not
        # disclose, increment or resolve either source-bound job.
        fp = scoped["fingerprint"]
        ids.extend(await post("", config.alertmanager_webhook_token, fp=fp))
        assert len(set(ids)) == 3
        if store == "postgres":
            async with sessions() as session:
                rows = await session.scalars(
                    select(OutboxEvent).where(OutboxEvent.diagnosis_id.in_(ids))
                )
                assert len(rows.all()) == 3
        await post("", config.alertmanager_webhook_token, resolved=True, fp=fp)
        assert (await repo.get_job(ids[2]))["alert_status"] == "resolved"
        assert (await repo.get_job(ids[0]))["alert_status"] == "firing"
        await post(SOURCE, TOKEN, resolved=True)
        assert (await repo.get_job(ids[0]))["alert_status"] == "resolved"
        assert (await repo.get_job(ids[1]))["alert_status"] == "firing"
    finally:
        if store == "postgres":
            async with sessions.begin() as session:
                await session.execute(
                    delete(DiagnosisJob).where(DiagnosisJob.diagnosis_id.in_(ids))
                )
            await engine.dispose()
