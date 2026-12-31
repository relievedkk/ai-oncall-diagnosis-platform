"""Replay real notifications via ASGI and, optionally, cached telemetry through MCP.

The only HTTP listener is a temporary loopback fixture. No model, real CLS
account, Prometheus instance or running application is used.
"""

import asyncio
import csv
import io
import json
import os
from contextlib import contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastmcp import Client, FastMCP
from langchain_mcp_adapters.tools import load_mcp_tools

from app.api import alerts as api
from app.config import config
from app.core.evidence import successful_observation
from app.evaluation.public_signals import evaluate
from app.evaluation.signal_metrics import STEP, _time
from app.evaluation.signal_replay import deliveries
from app.evaluation.signal_sources import frozen_history, load_inputs
from app.repositories.diagnosis import InMemoryDiagnosisRepository
from app.services import observability
from app.services.alert_diagnosis_service import AlertDiagnosisService
from app.services.health_inspection import _decode_metric, _metric_summary
from app.tools import service_observability as logs
from mcp_servers import monitor_server as monitor


@pytest.fixture(scope="module")
def verified_cache():
    cache = os.getenv("ONCALL_PUBLIC_SIGNAL_CACHE")
    if not cache:
        pytest.skip("set ONCALL_PUBLIC_SIGNAL_CACHE to a verified research cache")
    return Path(cache)


@pytest.fixture(scope="module")
def datasets(verified_cache):
    return load_inputs(verified_cache, frozen=True)[0]


async def test_real_cache_regenerates_the_entire_bundled_report(verified_cache):
    snapshot = Path(__file__).resolve().parents[1] / "static/public-signals-v1.json"
    regenerated = await evaluate(verified_cache, frozen=True)
    assert regenerated["passed"] and not regenerated["production_eligible"]
    assert regenerated == json.loads(snapshot.read_bytes())


async def test_frozen_notifications_over_authenticated_asgi(monkeypatch):
    repo = InMemoryDiagnosisRepository()
    service = AlertDiagnosisService(repository=repo, inline_worker=False)
    token = "offline-disposable-token"
    monkeypatch.setattr(config, "alertmanager_webhook_token", token)
    monkeypatch.setattr(api, "alert_diagnosis_service", service)
    app = FastAPI()
    app.include_router(api.router, prefix="/api")
    history = frozen_history()
    expected = sum(len(r["products"]) for r in history["incidents"])
    jobs = set()
    url = "/api/alerts/webhook"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local.test", trust_env=False
    ) as browser:

        async def post(batch):
            response = await browser.post(url, json=batch.model_dump(mode="json", by_alias=True))
            assert response.status_code == 202
            payload = response.json()
            assert payload["accepted"] and payload["received_alerts"] == len(batch.alerts)
            return payload["diagnosis_ids"]

        first = next(deliveries(history["incidents"][0], "firing"))
        denied = await browser.post(url, json=first.model_dump(mode="json", by_alias=True))
        assert denied.status_code == 401
        assert await repo.claim_outbox("untrusted", limit=1) == []
        browser.headers["Authorization"] = "Bearer " + token
        periods = []
        for event in history["incidents"]:
            firing = deliveries(event, "firing")
            retried = deliveries(event, "firing", alternate_time=True)
            resolved = deliveries(event, "resolved")
            for batch, duplicate, recovery in zip(firing, retried, resolved, strict=True):
                ids, again = await asyncio.gather(post(batch), post(duplicate))
                assert ids == again and len(ids) == len(batch.alerts)
                assert not jobs.intersection(ids)
                jobs.update(ids)
                periods.append((batch, recovery, ids))
        for batch, recovery, ids in periods:
            assert await asyncio.gather(post(recovery), post(recovery)) == [[], []]
            assert await post(batch) == ids
            for identifier in ids:
                job = await repo.get_job(identifier)
                assert job["alert_status"] == "resolved" and job["notification_count"] == 3
        pending = await repo.claim_outbox("no-network", limit=expected + 1)
        assert {r["diagnosis_id"] for r in pending} == jobs
        assert len(jobs) == len(pending) == expected


@contextmanager
def _prometheus(samples):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            request = urlsplit(self.path)
            params = parse_qs(request.query)
            if (
                request.path != "/api/v1/query_range"
                or params.get("step") != [str(STEP)]
                or params.get("limit") != ["33"]
                or self.headers.get("Authorization")
            ):
                self.send_error(400)
                return
            left, right = (int(float(params[k][0])) for k in ("start", "end"))
            if right - left != STEP * observability.INTERVALS:
                self.send_error(400)
                return
            values = [
                [stamp, str(samples[stamp])]
                for stamp in range(left, right + 1, STEP)
                if stamp in samples
            ]
            body = json.dumps(
                {
                    "status": "success",
                    "data": {
                        "resultType": "matrix",
                        "result": [{"metric": {"environment": "public-replay"}, "values": values}],
                    },
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        try:
            yield "http://127.0.0.1:" + str(server.server_port)
        finally:
            server.shutdown()
            worker.join(timeout=5)


@pytest.mark.integration
async def test_cloudwatch_http_monitor_mcp_and_dashboard_agree(monkeypatch, datasets):
    samples = {}
    totals = {"series": 0, "gaps": 0, "windows": 0}
    catalog = SimpleNamespace(
        resolve_name=lambda name: (name, {}), list_services=lambda: {"nab": {}}
    )
    monkeypatch.setattr(monitor, "service_catalog", catalog)
    with _prometheus(samples) as base:
        monkeypatch.setattr(config, "prometheus_base_url", base)
        async with (
            Client(monitor.mcp) as session,
            httpx.AsyncClient(
                base_url=base, trust_env=False, headers={"Accept-Encoding": "identity"}
            ) as client,
        ):
            tools = await load_mcp_tools(session.session)
            metric = next(tool for tool in tools if tool.name == "query_service_metric")
            for file, raw in sorted(datasets.items()):
                if "_cpu_utilization_" not in file:
                    continue
                samples.clear()
                for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
                    samples[_time(row["timestamp"])] = float(row["value"])
                totals["series"] += 1
                gaps = [ts for ts in range(min(samples), max(samples), STEP) if ts not in samples]
                totals["gaps"] += len(gaps)
                for end in gaps + [max(samples)]:
                    start = end - STEP * observability.INTERVALS
                    dashboard = await observability._query(client, "cpu", "cpu", start, STEP, 5)
                    blocks = await metric.ainvoke(
                        {
                            "metric": "cpu",
                            "service_name": "nab",
                            "interval": "5m",
                            "start_time": datetime.fromtimestamp(start, UTC).isoformat(),
                            "end_time": datetime.fromtimestamp(end, UTC).isoformat(),
                        }
                    )
                    result = _decode_metric(blocks)
                    expected = [samples.get(ts) for ts in range(start, end + 1, STEP)]
                    assert dashboard["points"] == expected
                    assert dashboard["latest"] == result["latest"] == samples.get(end)
                    assert dashboard["recent_change"] == result["recent_change"]
                    assert dashboard["is_demo"] and result["is_demo"]
                    assert not successful_observation("metric", result)
                    assert [pt["value"] for pt in result["data_points"]] == [
                        v for v in expected if v is not None
                    ]
                    if end in gaps:
                        assert result["data_status"] == dashboard["status"] == "stale"
                        assert "缺样" in _metric_summary("cpu", result)
                    else:
                        assert result["data_status"] == dashboard["status"] == "available"
                    totals["windows"] += 1
    assert totals == {"series": 10, "gaps": 8, "windows": 18}


@pytest.mark.integration
async def test_bgl_records_through_searchlog_mcp(monkeypatch, datasets):
    server = FastMCP("local public signal test")
    rows = []
    for i, line in enumerate(datasets["BGL_2k.log"].decode().splitlines()):
        fields = line.split(maxsplit=9)
        # Never provide the actual alert tag to the adapter.
        if fields[8] in {"ERROR", "FATAL", "CRITICAL"}:
            rows.append({"service": "bgl", "level": fields[8], "message": fields[9], "seq": i})
    expected = {row["seq"] for row in rows}
    entry = {"cls": {"region": "ap-test", "topic_id": "replay"}}
    monkeypatch.setattr(
        logs,
        "service_catalog",
        SimpleNamespace(
            resolve_name=lambda name: (name, entry), list_services=lambda: {"bgl": entry}
        ),
    )
    monkeypatch.setattr(config, "tool_result_max_bytes", 16384)
    active = []

    @server.tool(name="SearchLog")
    def search(Region: str, TopicId: str, From: int, To: int, Query: str, Limit: int) -> str:
        if (
            Region != "ap-test"
            or TopicId != "replay"
            or To - From != 900000
            or 'service:"bgl"' not in Query
            or len(active) > Limit
        ):
            raise ValueError("service or window mismatch")
        return json.dumps(
            {
                "Response": {
                    "environment": "public-replay",
                    "ListOver": True,
                    "Results": [{"LogJson": json.dumps(row)} for row in active],
                }
            }
        )

    async with Client(server) as session:
        tools = await load_mcp_tools(session.session)

        async def get_tools(**kwargs):
            return tools

        async def client():
            return SimpleNamespace(get_tools=get_tools)

        monkeypatch.setattr(logs, "get_mcp_client_with_retry", client)
        got = []
        for start in range(0, len(rows), 19):
            active[:] = rows[start : start + 19] + [
                {"service": "unrelated", "level": "ERROR", "message": "excluded-marker"}
            ]
            result = await logs.query_service_logs.ainvoke({"service_name": "bgl", "limit": 20})
            assert result["success"] and result["is_demo"] and result["excluded_count"] == 1
            assert "excluded-marker" not in str(result)
            assert not successful_observation("log", result)
            got.extend(json.loads(row["LogJson"])["seq"] for row in result["records"])
        assert set(got) == expected and len(got) == len(expected) == 388
