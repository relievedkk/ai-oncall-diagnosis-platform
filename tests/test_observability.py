"""No network calls, provider credentials or live deployment are required."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api import observability as api
from app.config import config
from app.db.models import DiagnosisJob
from app.services import observability as monitor, organization
from app.services.catalog_schema import Catalog, load_catalog
from app.services.service_catalog import ServiceCatalog

BASE = "/api/observability/services"


@pytest.mark.parametrize(
    "services",
    [
        {"a": {"depends_on": ["not-a-service"]}},
        {"a": {"depends_on": ["a"]}},
        {"a": {"aliases": ["b"]}, "B": {}},
        {"a": {"prometheus_job": "shared"}, "b": {"prometheus_job": "shared"}},
        {"a": {"prometheus_job": 'invalid"}'}},
        {"a": {"metrics": {"unsupported": "x"}}},
        {"a": {"metrics": {"up": "   "}}},
        {"a": {"cls": {"region": "unknown"}}},
        {"a": {"depends_on": ["b", "b"]}, "b": {}},
        {"a": {"unexpected": "entry"}},
    ],
)
def test_catalog_preflight_fails_on_ambiguous_input(services):
    with pytest.raises(ValueError):
        Catalog.model_validate({"services": services})


def test_cycles_are_representable_and_resolution_prefers_service(tmp_path):
    path = tmp_path / "catalog.json"
    path.write_text('{"services":{"a":{"depends_on":["b"]},"b":{"depends_on":["a"]}}}')
    catalog = ServiceCatalog(str(path))
    assert catalog.resolve({"service": "b", "job": "a"})[0] == "b"
    path.write_text('{"services":{"a":{},"a":{}}}')
    with pytest.raises(ValueError):
        load_catalog(path)
    catalog.reload()
    assert not catalog.available and catalog.list_services() == {}


def matrix(*rows):
    return {
        "status": "success",
        "data": {"resultType": "matrix", "result": [{"values": values} for values in rows]},
    }


def test_mixed_series_aggregation_preserves_gaps_and_non_finite_samples():
    end = monitor.INTERVALS
    two = matrix([[0, "NaN"], [end, "1"]], [[end, "0"]])
    result = monitor._summarize("up", two, 0, 1)
    assert result["up_targets"] == 1 and result["current_series"] == 2
    assert result["latest"] == 0 and result["points"][:-1] == [None] * end
    latency = matrix([[end, ".5"]], [[end, ".05"]])
    assert monitor._summarize("latency_p95", latency, 0, 1)["latest"] == 0.5
    assert monitor._summarize("request_rate", latency, 0, 1)["latest"] == 0.55
    stale = monitor._summarize("up", matrix([[end - 1, "1"]]), 0, 1)
    assert stale["status"] == "stale" and stale["latest"] is None
    assert monitor._summarize("up", matrix([[end, "+Inf"]]), 0, 1)["status"] == "no_data"
    assert monitor._summarize("up", matrix(*([[]] * 33)), 0, 1)["status"] == "partial"
    with pytest.raises(ValueError):
        monitor._summarize("up", matrix([[end, "2"]]), 0, 1)


async def test_bounded_transport_isolated_per_metric_and_zero_traffic(monkeypatch):
    queries = []

    def handler(request):
        q = request.url.params
        assert request.url.path == "/proxy/api/v1/query_range"
        assert request.url.host == "metrics.invalid"
        assert int(q["end"]) - int(q["start"]) == 3600 == 30 * int(q["step"])
        assert request.headers["accept-encoding"] == "identity"
        query = q["query"]
        queries.append(query)
        if query == "too_slow":
            raise httpx.ReadTimeout("ignore timeout details")
        if query == "redirect":
            return httpx.Response(307, headers={"Location": "https://elsewhere.invalid"})
        if query == "broken":
            return httpx.Response(200, content=b"-" * (monitor.MAX_BYTES + 1))
        if query == "ratio":
            return httpx.Response(200, json=matrix())
        return httpx.Response(200, json=matrix([[int(q["end"]), "0"]]))

    original = httpx.AsyncClient
    monkeypatch.setattr(config, "prometheus_base_url", "https://metrics.invalid/proxy/")
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **opts: original(**opts, transport=httpx.MockTransport(handler)),
    )
    entry = {
        "prometheus_job": "orders-api",
        "metrics": {
            "cpu": "too_slow",
            "request_rate": "rps",
            "error_rate": "ratio",
            "memory": "broken",
            "latency_p95": "redirect",
        },
    }
    result = await monitor.read_metrics("orders", entry, 60)
    assert len(queries) == 6 and 'up{job="orders-api"}' in queries
    assert {name: data["status"] for name, data in result["metrics"].items()} == {
        "cpu": "timeout",
        "request_rate": "available",
        "error_rate": "no_traffic",
        "memory": "partial",
        "latency_p95": "unavailable",
        "up": "available",
    }


@pytest.fixture
async def web(tmp_path, monkeypatch):
    path = tmp_path / "catalog.json"
    path.write_text(
        json.dumps(
            {
                "services": {
                    "orders": {
                        "depends_on": ["private-service"],
                        "runbook": ["inspect requests"],
                        "cls": {"topic_id": "internal-topic", "region": "ap-test"},
                        "metrics": {"cpu": "trusted_expression"},
                    },
                    "private-service": {"owner": "private-owner"},
                }
            }
        )
    )
    catalog = ServiceCatalog(str(path))
    monkeypatch.setattr(api, "service_catalog", catalog)
    monkeypatch.setattr(config, "team_isolation_enabled", True)
    monkeypatch.setattr(config, "auth_enabled", True)
    team = organization.Team(id="a", name="Sales", services=["orders"], members=["alice"])
    monkeypatch.setattr(organization, "directory", lambda: organization.Directory(teams=[team]))
    engine = create_engine("sqlite://")
    DiagnosisJob.__table__.create(engine)
    with Session(engine) as session, session.begin():
        for n in range(15):
            session.add(
                DiagnosisJob(
                    diagnosis_id=f"d-{n}",
                    event_key=f"event-{n}",
                    service="orders" if n != 14 else "private-service",
                    trigger="manual" if n == 12 else "alertmanager",
                    status="completed",
                    alert_status="resolved" if n == 13 else "firing",
                    severity="critical" if n == 1 else "warning",
                    alert_name="SlowRequest",
                    alert_payload={"labels": {"instance": "node-a"}, "unrelated": "do-not-expose"},
                )
            )

    @asynccontextmanager
    async def sessions():
        with Session(engine) as session:
            yield SimpleNamespace(execute=AsyncMock(wraps=session.execute))

    monkeypatch.setattr(api.database_manager, "session_factory", sessions)
    read = AsyncMock(return_value={"metrics": {}})
    monkeypatch.setattr(api, "read_metrics", read)
    app = FastAPI()

    @app.middleware("http")
    async def identity(request, call_next):
        username = request.headers.get("user", "alice")
        if username != "anonymous":
            request.state.auth_kind = "session"
            request.state.principal = SimpleNamespace(
                user_id=1, username=username, role="admin" if username == "admin" else "operator"
            )
        return await call_next(request)

    app.include_router(api.router, prefix="/api")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        yield client, read, catalog
    engine.dispose()


async def test_inventory_and_selected_details_use_the_same_team_filter(web):
    client, read, _ = web
    response = await client.get(BASE)
    assert response.headers["cache-control"] == "no-store"
    assert "private-" not in response.text
    assert response.json() == {
        "services": [
            {
                "name": "orders",
                "display_name": "orders",
                "owner": None,
                "depends_on": [],
                "components": [],
                "active": 12,
                "critical": 1,
            }
        ]
    }
    assert (await client.get(BASE, headers={"user": "anonymous"})).status_code == 401
    assert (await client.get(BASE, headers={"user": "nobody"})).json() == {"services": []}
    full = (await client.get(BASE, headers={"user": "admin"})).json()
    assert full["services"][0]["depends_on"] == ["private-service"]
    assert (await client.get(BASE + "/private-service")).status_code == 404
    assert (await client.get(BASE + "/unknown")).status_code == 404
    assert (await client.get(BASE + "/orders?minutes=30")).status_code == 422
    read.assert_not_awaited()
    detail = await client.get(BASE + "/orders?minutes=360&query=x&url=http://ignored.invalid")
    assert detail.status_code == 200
    assert "trusted_expression" not in detail.text and "internal-topic" not in detail.text
    assert "do-not-expose" not in detail.text
    assert detail.json()["active"] == 12 and len(detail.json()["alerts"]) == 10
    assert detail.json()["alerts"][0]["instance"] == "node-a"
    name, entry, minutes = read.await_args.args
    assert (name, entry["metrics"]["cpu"], minutes) == ("orders", "trusted_expression", 360)


async def test_bad_catalog_is_distinct_from_no_authorized_services(web):
    client, read, catalog = web
    catalog.available = False
    assert (await client.get(BASE)).status_code == 503
    read.assert_not_awaited()
