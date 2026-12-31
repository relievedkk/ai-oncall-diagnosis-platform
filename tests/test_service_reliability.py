from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as Row

import pytest
from pydantic import ValidationError

from app.core.model_protection import ModelObserver, UsageCapture, capture_usage
from app.core.operation_trace import finish_attempt, start_attempt, traceparent
from app.services.catalog_schema import SLO, Availability
from app.services.incident_groups import SilenceDecision, correlate, group_alerts
from app.services.reliability import budget, evaluate, parse_availability

NOW = datetime.now(UTC)


async def test_authenticated_silence_contract(monkeypatch):
    import httpx
    from fastapi import FastAPI

    from app.api import operations
    from app.config import config
    from app.core.auth import ApiKeyMiddleware
    from app.services.auth_service import SessionPrincipal, auth_service

    async def identity(token):
        return SessionPrincipal(
            1, "duty", "值班员", token, NOW + timedelta(hours=1), auth_service.hash_secret("csrf")
        )

    for key, value in {
        "auth_enabled": True,
        "web_login_enabled": True,
        "api_key": "unit-test",
        "team_isolation_enabled": False,
    }.items():
        monkeypatch.setattr(config, key, value)
    monkeypatch.setattr(auth_service, "get_principal", identity)
    app = FastAPI()
    app.add_middleware(ApiKeyMiddleware)
    app.include_router(operations.router, prefix="/api")
    body = {"reason": "specific_text_not_for_error_echo", "minutes": 15, "version": 0}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test/api/aiops/",
        cookies={config.session_cookie_name: "viewer", config.csrf_cookie_name: "csrf"},
    ) as client:
        url = "jobs/job-id/silence"
        assert (await client.post(url, json=body)).status_code == 403
        assert (
            await client.post(url, json=body, headers={"X-API-Key": "unit-test"})
        ).status_code == 403
        client.headers["X-CSRF-Token"] = "csrf"
        assert (await client.post(url, json=body)).status_code == 403
        client.cookies.set(config.session_cookie_name, "operator")
        response = await client.post(url, json=dict(body, service="alternate"))
        assert response.status_code == 422 and body["reason"] not in response.text
        assert (await client.get("incidents?window=0")).status_code == 422
        assert (await client.get("slo?days=1000")).status_code == 422
        assert (await client.get("availability?service=unknown")).status_code == 404


async def test_availability_is_catalog_only_and_handles_missing_monitor(monkeypatch):
    import httpx

    from app.config import config
    from app.services.reliability import availability

    monkeypatch.setattr(config, "prometheus_base_url", "http://monitor.invalid")
    entry = {
        "prometheus_job": "orders",
        "slo": {"availability": {"counter": "api_total", "status_label": "code"}},
    }

    async def handler(self, request):
        assert request.url.host == "monitor.invalid"
        assert request.url.path == "/api/v1/query"
        assert (
            request.url.params["query"]
            == "sum by (code, environment, is_demo, demo, source, data_source, scope, "
            'provenance, production_eligible) (increase(api_total{job="orders"}[7d]))'
        )
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "resultType": "vector",
                    "result": [
                        {"metric": {"code": "200"}, "value": [0, "3000"]},
                        {"metric": {"code": "503"}, "value": [0, "4"]},
                    ],
                },
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handler)
    result = await availability("test", entry, 7)
    assert result["state"] == "exhausted" and result["total"] == 3004

    async def timeout(self, request):
        raise httpx.ReadTimeout("offline")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", timeout)
    assert await availability("test", entry, 7) == {"state": "unavailable"}


def test_delivery_context_is_job_bound():
    from app.core.operation_trace import delivery_parent, span_id, verified_parent

    headers = {"traceparent": traceparent("abc", "outbox:15")}
    assert verified_parent("abc", headers) == span_id("abc", "outbox:15")
    assert verified_parent("other", headers) is None
    assert verified_parent("abc", {"traceparent": "untrusted"}) is None
    token = delivery_parent.set(verified_parent("abc", headers))
    try:
        attempt = start_attempt([], 1, NOW)[0]
        assert attempt["parent"] == span_id("abc", "outbox:15")
    finally:
        delivery_parent.reset(token)
    assert start_attempt([], 1, NOW)[0]["parent"] is None


def test_redacted_silence_and_schema():
    for values in (
        {"minutes": 10},
        {"minutes": -1},
        {"reason": "  "},
        {"version": -1},
        {"service": "other"},
    ):
        with pytest.raises(ValidationError):
            SilenceDecision(**({"version": 0, "minutes": 15, "reason": "test"} | values))
    assert (
        "secret-token"
        not in SilenceDecision(
            version=0, minutes=15, reason="Authorization: Bearer secret-token"
        ).reason
    )
    with pytest.raises(ValidationError):
        SLO(target_percent=100)
    with pytest.raises(ValidationError):
        Availability(counter='injected{host="other"}')


def _alert(name, offset=0, level="warning", status="firing"):
    return Row(
        service=name,
        alert_name="HighError",
        diagnosis_id=f"{name}-{offset}",
        severity=level,
        created_at=NOW + timedelta(minutes=offset),
        instance="node",
        notification_count=2,
        status="queued",
        alert_status=status,
        resolved_at=None,
        last_notified_at=None,
        silence=Row(
            version=2,
            reason="test",
            actor_name="duty",
            created_at=NOW,
            expires_at=NOW + timedelta(minutes=10),
        ),
    )


def test_windows_escalation_expiry_and_resolution():
    rows = [
        _alert("web"),
        _alert("web", 14, "critical"),
        _alert("web", 16),
        _alert("web", 17, "p0"),
        _alert("web", 19, status="resolved"),
        _alert("other"),
    ]
    groups = group_alerts(rows, NOW, 15)
    assert len(groups) == 4
    assert groups[0]["lead"] == "web-14" and groups[0]["notifications"] == 4
    assert [g["view"] for g in groups] == ["active", "active", "muted", "resolved"]
    assert group_alerts(rows[-1:], NOW + timedelta(minutes=10), 15)[0]["view"] == "active"


def test_visible_path_only_cycle_safe():
    groups = group_alerts(
        [_alert("web"), _alert("db", -4), _alert("store", -2), _alert("slow", 40)], NOW, 15
    )
    graph = {
        k: {"depends_on": v}
        for k, v in {"web": ["db", "private", "slow"], "db": ["store"], "store": ["web"]}.items()
    }
    page = [g for g in groups if g["service"] == "web"]
    correlate(page, groups, graph, 15)
    assert [link["path"] for link in page[0]["links"]] == [["web", "db"], ["web", "db", "store"]]
    assert page[0]["links"][0]["delta_seconds"] == -240


def test_budgets_and_latency_boundaries():
    assert budget(0, 0, 99, 10)["state"] == "no_data"
    assert budget(100, 1, 99, 20)["remaining"] == 0
    assert budget(2, 1, 99, 10)["state"] == "insufficient"

    def job(status, age, elapsed=None):
        start = NOW - timedelta(seconds=age)
        return Row(
            status=status,
            diagnosis_id="x",
            created_at=start,
            alert_name="latency",
            model_calls=1,
            metered_calls=0,
            input_tokens=0,
            output_tokens=0,
            completed_at=start + timedelta(seconds=elapsed) if elapsed else None,
        )

    rows = [
        job("completed", 70, 60),
        job("completed", 70, 61),
        job("running", 61),
        job("queued", 60),
        job("failed", 10),
        job("completed", 30),
    ]
    score = evaluate("api", rows, {"minimum_samples": 5, "deadline_seconds": 60}, NOW)
    assert (score["total"], score["pending"], score["bad"]) == (5, 1, 4)
    assert score["state"] == "exhausted" and score["latency"]["p95"] == 61
    assert not score["cost"]["complete"]
    assert evaluate("api", rows, {}, NOW, True)["actual"] is None


def test_http_health_missing_and_invalid():
    policy = Availability(counter="http_requests_total")

    def payload(value):
        return {
            "status": "success",
            "data": {
                "resultType": "vector",
                "result": [
                    {"metric": {"status": str(code)}, "value": [0, str(count)]}
                    for code, count in value
                ],
            },
        }

    assert parse_availability(payload([]), policy)["state"] == "no_data"
    assert parse_availability(payload([(200, 999), (503, 1)]), policy)["state"] == "ok"
    for invalid in ([(200, "NaN")], [(200, -1)], [("other", 1)]):
        with pytest.raises(ValueError):
            parse_availability(payload(invalid), policy)


async def test_model_observations_exclude_payload_and_survive_reclaim(monkeypatch):
    async def reserve(*args):
        pass

    monkeypatch.setattr("app.core.model_protection.reserve_model_input", reserve)
    capture = UsageCapture()
    observer = ModelObserver()
    with capture_usage(capture):
        for key in ("a", "b"):
            await observer.on_chat_model_start(
                {}, ["private"], run_id=key, invocation_params={"model": "private"}
            )
        await observer.on_llm_error(RuntimeError("private"), run_id="b")
        await observer.on_llm_end(
            Row(
                generations=[
                    [Row(message=Row(usage_metadata={"input_tokens": 2, "output_tokens": 3}))]
                ]
            ),
            run_id="a",
        )
    previous = start_attempt(None, 1, NOW)
    history = finish_attempt(start_attempt(previous, 2, NOW), "completed", NOW, capture)
    assert previous[0]["status"] == "running" and history[0]["status"] == "lease_lost"
    assert "private" not in str(history)
    assert (
        history[1]["models"][0]["input_tokens"] == 2
        and history[1]["models"][1]["status"] == "error"
    )
    assert len(traceparent("case", "ingest")) == 55
