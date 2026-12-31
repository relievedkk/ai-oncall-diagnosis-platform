"""Real router, SQL visibility, login, PKCE and signed OIDC tokens with local transports."""

import json
import secrets
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from authlib.integrations.httpx_client.oauth2_client import httpx2
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from fastapi import FastAPI
from joserfc import jwt
from joserfc.jwk import RSAKey
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.api import aiops, alerts, auth, handoff, observability, reviews
from app.config import config
from app.core.auth import ApiKeyMiddleware
from app.db.models import (
    DiagnosisEvidence,
    DiagnosisHandoffEvent,
    DiagnosisJob,
    DiagnosisReport,
    DiagnosisStep,
    IncidentReview,
    User,
    WebSession,
)
from app.db.session import database_manager
from app.repositories.diagnosis import SQLAlchemyDiagnosisRepository
from app.services.alert_diagnosis_service import AlertDiagnosisService
from app.services.auth_service import auth_service
from app.services.oidc import FLOW_COOKIE
from app.services.organization import validate_organization

ISSUER = "https://id.example.org"
CALLBACK = "/api/auth/sso/callback"
BASE = "https://oncall.example.org"
MAPPING = {
    "issuer": ISSUER,
    "subjects": {"alpha": "sub-123"},
    "teams": [
        {"id": "a", "name": "甲", "members": ["alpha"], "services": ["pay"]},
        {"id": "b", "name": "乙", "members": ["bravo"], "services": ["db"]},
    ],
}


@pytest.fixture
def setup(monkeypatch, tmp_path):
    path = tmp_path / "org.json"
    path.write_text(json.dumps(MAPPING), encoding="utf-8")
    for key, value in {
        "auth_enabled": True,
        "web_login_enabled": True,
        "team_isolation_enabled": True,
        "organization_path": str(path),
        "oidc_enabled": False,
        "api_key": secrets.token_urlsafe(48),
        "session_cookie_secure": True,
        "oidc_authorize_url": ISSUER + "/authorize",
        "oidc_token_url": ISSUER + "/token",
        "oidc_jwks_url": ISSUER + "/keys",
        "oidc_issuer": ISSUER,
        "oidc_redirect_uri": BASE + CALLBACK,
        "oidc_client_id": "oncall",
        "oidc_client_secret": secrets.token_urlsafe(32),
        "oidc_flow_secret": secrets.token_urlsafe(48),
    }.items():
        monkeypatch.setattr(config, key, value)
    return path


@pytest.fixture
async def browser(setup, monkeypatch):
    engine = create_engine("sqlite://")
    for model in (
        User,
        WebSession,
        DiagnosisJob,
        DiagnosisHandoffEvent,
        DiagnosisStep,
        DiagnosisEvidence,
        DiagnosisReport,
        IncidentReview,
    ):
        model.__table__.create(engine)
    password_hash = auth_service.password_hash.hash("test-password")
    with Session(engine) as session, session.begin():
        for i, name in enumerate(["alpha", "bravo", "unassigned", "admin"], start=1):
            session.add(
                User(
                    id=i,
                    username=name,
                    display_name=name,
                    password_hash=password_hash,
                    role="admin" if name == "admin" else "operator",
                )
            )
        for job, service, trigger, payload in [
            ("pay-job", "pay", "alertmanager", {}),
            ("db-job", "db", "alertmanager", {}),
            ("own", "pay", "manual", {"owner": "user:1"}),
            ("legacy", "pay", "manual", {}),
        ]:
            session.add(
                DiagnosisJob(
                    diagnosis_id=job,
                    event_key=job,
                    trigger=trigger,
                    service=service,
                    status="completed",
                    alert_status="firing",
                    alert_payload=payload,
                )
            )

    @asynccontextmanager
    async def sessions():
        with Session(engine, expire_on_commit=False) as session:
            yield SimpleNamespace(
                execute=AsyncMock(wraps=session.execute),
                scalar=AsyncMock(wraps=session.scalar),
                get=AsyncMock(wraps=session.get),
                scalars=AsyncMock(wraps=session.scalars),
                add=session.add,
                commit=AsyncMock(wraps=session.commit),
                get_bind=session.get_bind,
            )

    sessions.begin = sessions
    monkeypatch.setattr(database_manager, "session_factory", sessions)
    service = AlertDiagnosisService(SQLAlchemyDiagnosisRepository(sessions), inline_worker=False)
    monkeypatch.setattr(aiops, "alert_diagnosis_service", service)
    monkeypatch.setattr(alerts, "alert_diagnosis_service", service)
    app = FastAPI()
    app.add_middleware(ApiKeyMiddleware)
    for module in (auth, aiops, alerts, handoff, observability, reviews):
        app.include_router(module.router, prefix="/api")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as client:
        yield client, engine
    engine.dispose()


async def _login(client, username):
    return await client.post(
        "/api/auth/login", json={"username": username, "password": "test-password"}
    )


async def test_teams_visibility_for_search_stats_detail_handoff_and_sse(browser, monkeypatch):
    client, _ = browser
    assert (await client.get("/api/auth/sso")).json() == {"enabled": False}
    assert (await client.get("/api/auth/sso/start")).status_code == 404
    assert (await _login(client, "alpha")).status_code == 200
    who = await client.get("/api/auth/me")
    assert who.headers["X-OnCall-Scope"] == "team" and who.headers["Cache-Control"] == "no-store"
    scope = await client.get("/api/organization")
    assert scope.json()["restricted"] and "bravo" not in scope.text and "sub-123" not in scope.text
    assert scope.headers["cache-control"] == "no-store"
    jobs = "/api/aiops/jobs"
    assert [j["diagnosis_id"] for j in (await client.get(jobs)).json()["jobs"]] == ["pay-job"]
    workspace = "/api/aiops/workspace"
    assert (await client.get(workspace)).json()["status_counts"] == {"completed": 1}
    assert (await client.get(workspace + "?q=db")).json()["total"] == 0
    assert (await client.get(jobs + "/pay-job")).status_code == 200
    assert (await client.get("/api/aiops/insights")).json()["n"] == 1
    assert (await client.get("/api/aiops/insights?service=db")).json()["n"] == 0
    assert (await client.get("/api/aiops/reviews")).json()["total"] == 1
    assert (await client.get("/api/aiops/reviews?service=db")).json()["total"] == 0
    monkeypatch.setattr(
        observability,
        "service_catalog",
        SimpleNamespace(
            available=True, list_services=lambda: {"pay": {"depends_on": ["db"]}, "db": {}}
        ),
    )
    service_url = "/api/observability/services"
    (service,) = (await client.get(service_url)).json()["services"]
    assert service["name"] == "pay" and service["active"] == 1 and not service["depends_on"]
    assert (await client.get(service_url + "/db")).status_code == 404
    csrf = {"X-CSRF-Token": client.cookies[config.csrf_cookie_name]}
    for job in ["db-job", "legacy", "own"]:
        for suffix in ["", "/events", "/handoff", "/review"]:
            assert (await client.get(f"{jobs}/{job}{suffix}")).status_code == 404
        res = await client.post(
            f"{jobs}/{job}/handoff", headers=csrf, json={"action": "claim", "version": 0}
        )
        assert res.status_code == 404
    for path in ["chat", "aiops", "aiops/jobs", "upload", "index_directory", "debug"]:
        assert (await client.post("/api/" + path, headers=csrf)).status_code == 403
    for path in ["knowledge", "remediations", "feedback/summary", "unscoped-future-endpoint"]:
        assert (await client.get("/api/" + path)).status_code == 403
    assert (await _login(client, "bravo")).status_code == 200
    assert (await client.get(workspace)).json()["jobs"][0]["service"] == "db"
    assert (await _login(client, "unassigned")).status_code == 200
    assert (await client.get(workspace)).json()["total"] == 0
    assert (await _login(client, "admin")).status_code == 200
    assert "X-OnCall-Scope" not in (await client.get("/api/auth/me")).headers
    assert (await client.get(workspace)).json()["total"] == 3
    scope = (await client.get("/api/organization")).json()
    assert not scope["restricted"] and len(scope["teams"]) == 2
    assert scope["teams"][0]["members"] == ["alpha"]
    assert (await client.get(workspace, headers={"X-API-Key": config.api_key})).json()["total"] == 3


@pytest.mark.parametrize(
    "change", ["duplicate", "bad_https", "cookie", "issuer", "bad_key", "admin"]
)
def test_invalid_configuration_fails_closed(setup, monkeypatch, change):
    monkeypatch.setattr(config, "oidc_enabled", True)
    if change == "duplicate":
        setup.write_text('{"teams":[],"teams":[]}', encoding="utf-8")
    else:
        k, v = {
            "bad_https": ("oidc_token_url", "http://id.example.org/token"),
            "cookie": ("session_cookie_secure", False),
            "issuer": ("oidc_issuer", "https://other.example.org"),
            "bad_key": ("oidc_flow_secret", config.api_key),
            "admin": ("admin_username", "alpha"),
        }[change]
        monkeypatch.setattr(config, k, v)
    with pytest.raises(RuntimeError):
        validate_organization()


@pytest.mark.parametrize(
    "failure",
    [None, "state", "nonce", "expired", "issuer", "aud", "unknown", "disabled", "signature"],
)
async def test_sso_end_to_end(browser, monkeypatch, failure):
    client, engine = browser
    monkeypatch.setattr(config, "oidc_enabled", True)
    validate_organization()
    if failure == "disabled":
        with Session(engine) as session, session.begin():
            session.get(User, 1).is_active = False
    assert (await _login(client, "alpha")).status_code == 401
    assert (await client.get("/api/auth/sso")).json() == {"enabled": True}
    redirect = await client.get("/api/auth/sso/start")
    assert redirect.status_code == 303
    assert (
        "Secure" in redirect.headers["set-cookie"] and "HttpOnly" in redirect.headers["set-cookie"]
    )
    query = parse_qs(urlparse(redirect.headers["location"]).query)
    assert query["redirect_uri"] == [BASE + CALLBACK]
    assert query["code_challenge_method"] == ["S256"] and "code_verifier" not in query
    key = RSAKey.generate_key(parameters={"kid": "current"})
    now = int(time.time())
    claims = {
        "sub": "unknown" if failure == "unknown" else "sub-123",
        "iss": ISSUER + "/bad" if failure == "issuer" else ISSUER,
        "aud": "other" if failure == "aud" else config.oidc_client_id,
        "nonce": "wrong" if failure == "nonce" else query["nonce"][0],
        "exp": now - 1000 if failure == "expired" else now + 600,
        "iat": now,
    }
    signed = jwt.encode(
        {"alg": "RS256", "kid": "current"},
        claims,
        RSAKey.generate_key() if failure == "signature" else key,
    )
    outbound = []

    async def transport(self, request):
        url = str(request.url)
        outbound.append(url)
        if url == config.oidc_token_url:
            params = parse_qs(request.content.decode())
            assert params["code"] == ["example"]
            assert (
                create_s256_code_challenge(params["code_verifier"][0]) == query["code_challenge"][0]
            )
            return httpx2.Response(
                200,
                json={
                    "access_token": "test-only",
                    "token_type": "Bearer",
                    "id_token": signed,
                },
            )
        assert url == config.oidc_jwks_url and "Authorization" not in request.headers
        return httpx.Response(200, json={"keys": [key.as_dict(private=False)]})

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", transport)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", transport)
    params = {"state": "x" * 64 if failure == "state" else query["state"][0], "code": "example"}
    callback = await client.get(CALLBACK, params=params)
    assert FLOW_COOKIE not in client.cookies
    assert callback.headers["cache-control"] == "no-store"
    assert callback.status_code == 303
    assert outbound == ([] if failure == "state" else [config.oidc_token_url, config.oidc_jwks_url])
    if failure:
        assert callback.headers["location"] == "/login?sso=failed"
        assert config.session_cookie_name not in client.cookies
        return
    assert callback.headers["location"] == "/"
    assert (await client.get("/api/auth/me")).json()["username"] == "alpha"
    assert (await client.get(CALLBACK, params=params)).headers["location"] == "/login?sso=failed"
    with Session(engine) as session:
        token = session.scalar(select(WebSession))
        assert token and token.token_hash != client.cookies[config.session_cookie_name]
    monkeypatch.setattr(config, "oidc_enabled", False)
    assert (await client.get("/api/auth/me")).status_code == 401
