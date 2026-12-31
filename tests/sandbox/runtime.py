"""Isolated test entrypoints. This file is deliberately absent from the deployed runtime image."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import ssl
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from sqlalchemy import select

from oncall_ops import fleet, fleet_targets as targets, sandbox_plan as plan
from oncall_ops.fleet_engine import CONTAINERS, base_report, failure
from oncall_ops.fleet_targets import Halt

ENV = os.environ


def protected_file(key, filename):
    path = Path("/runtime") / filename
    with path.open("x", encoding="utf8") as file:
        file.write(ENV[key])
    return str(path)


def checkout():
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    available = True

    @app.get("/metrics")
    async def metrics():
        return Response(
            f"oncall_sandbox_ready {int(available)}\n", media_type="text/plain; version=0.0.4"
        )

    @app.get("/checkout")
    async def get():
        return Response(status_code=200 if available else 503)

    @app.post("/control/{value}")
    async def change(request: Request, value: int):
        nonlocal available
        if value not in (0, 1) or not secrets.compare_digest(
            request.headers.get("authorization", ""), "Bearer " + ENV["LAB_CONTROL"]
        ):
            return Response(status_code=403)
        available = bool(value)
        return Response(status_code=204)

    uvicorn.run(app, host="0.0.0.0", port=9100, access_log=False)


def api():
    from app.api import alerts, business_sources
    from app.core.auth import ApiKeyMiddleware
    from app.core.fleet_identity import NONCE, RECEIPT, FleetIdentityMiddleware

    protected_file("LAB_SENDER", "receiver.token")
    internal = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    internal.add_middleware(ApiKeyMiddleware)
    internal.add_middleware(FleetIdentityMiddleware)
    internal.include_router(alerts.router, prefix="/api")
    internal.include_router(business_sources.router, prefix="/api")

    @internal.get("/live")
    async def live():
        return {"status": "alive"}

    # Only the lab client can read the two exact URLs. The API key stays inside this test process.
    gateway = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @gateway.get("/live")
    @gateway.get("/api/aiops/jobs")
    @gateway.get("/api/aiops/workspace")
    async def check(request: Request):
        path = request.url.path
        query = request.url.query
        nonce = request.headers.get(NONCE, "")
        headers = {NONCE: nonce}
        if not re.fullmatch("[0-9a-f]{32}", nonce):
            return Response(status_code=400)
        if path == "/live":
            if query or "authorization" in request.headers:
                return Response(status_code=403)
        else:
            match = r"limit=1" if path.endswith("jobs") else "limit=1&q=" + targets.DIAGNOSIS
            if not re.fullmatch(match, query) or not secrets.compare_digest(
                request.headers.get("authorization", ""), "Bearer " + ENV["LAB_READER"]
            ):
                return Response(status_code=403)
            headers["X-API-Key"] = ENV["API_KEY"]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=internal), base_url="http://local"
        ) as client:
            response = await client.get(path + ("?" + query if query else ""), headers=headers)
        return Response(
            content=response.content,
            status_code=response.status_code,
            media_type="application/json",
            headers={
                RECEIPT: response.headers.get(RECEIPT, ""),
                targets.GATEWAY: ENV["LAB_MARKER"],
                "Cache-Control": "private, no-store",
            },
        )

    @gateway.post("/api/alerts/sources/" + plan.SOURCE)
    async def intake(request: Request):
        token = request.headers.get("authorization", "")
        if not secrets.compare_digest(token, "Bearer " + ENV["LAB_SENDER"]):
            return Response(status_code=401)
        body = await request.body()
        if len(body) > 262144:
            return Response(status_code=413)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=internal), base_url="http://local"
        ) as client:
            reply = await client.post(
                request.url.path,
                headers={"Authorization": token, "Content-Type": "application/json"},
                content=body,
            )
        return Response(reply.content, status_code=reply.status_code, media_type="application/json")

    uvicorn.run(
        gateway,
        host="0.0.0.0",
        port=443,
        access_log=False,
        ssl_keyfile=protected_file("LAB_KEY", "key.pem"),
        ssl_certfile=protected_file("LAB_CERT", "cert.pem"),
    )


async def metric(client):
    response = await client.get(
        "http://prometheus:9090/api/v1/query", params={"query": plan.METRIC}
    )
    response.raise_for_status()
    rows = response.json()["data"]["result"]
    if len(rows) != 1:
        raise ValueError("metric count")
    ts, value = rows[0]["value"]
    return {"timestamp": float(ts), "value": float(value)}


async def measured_fixture(_prompt, **_kwargs):
    """Substitute only model planning and execution. Retain the normal runner and evidence path."""
    async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
        point = await metric(client)
        probe = await client.get("http://checkout:9100/checkout")
        if probe.status_code != 503 or point["value"] != 0:
            raise Halt("symptom_not_observed")
    yield {
        "type": "report",
        "report": "Local drill only. The checkout endpoint returned 503. Root cause not inferred.",
        "diagnosis_result": {"outcome": "insufficient_evidence", "diagnosis_complete": False},
        "tool_evidence": [
            {
                "evidence_type": "metric",
                "source": "sandbox_prometheus",
                "success": True,
                "query": {"metric_name": "up", "service_name": "checkout"},
                "result": {"data_status": "ok", "success": True, "data_points": [point]},
            }
        ],
    }


def consumer():
    from app.celery_app import celery_app
    from app.services.diagnosis_runner import aiops_service

    aiops_service.execute = measured_fixture
    celery_app.worker_main(
        [
            "worker",
            "--pool=solo",
            "--concurrency=1",
            "--without-mingle",
            "--without-gossip",
            "--queues=diagnosis.default",
            "--loglevel=WARNING",
        ]
    )


async def wait_for(operation, seconds=75):
    async with asyncio.timeout(seconds):
        while True:
            try:
                result = await operation()
                if result:
                    return result
            except (httpx.HTTPError, ValueError, KeyError):
                pass
            await asyncio.sleep(0.35)


async def read_job(db, phase):
    from app.db.models import DiagnosisJob as Job, OutboxEvent as Event

    async with db.session_factory() as session:
        records = (
            await session.execute(
                select(Job, Event).outerjoin(Event, Job.diagnosis_id == Event.diagnosis_id)
            )
        ).all()
        if not records:
            return None
        if len(records) != 1:
            raise Halt("duplicate_cycle")
        job, outbox = records[0]
        if job.status in ("failed", "interrupted", "dead_lettered", "retrying"):
            raise Halt("consumer_failure")
        if (
            outbox is None
            or outbox.event_type != "diagnosis.requested"
            or job.ingest_source != plan.SOURCE
        ):
            raise Halt("audit_mismatch")
        if job.status == "completed" and job.alert_status == phase and outbox.status == "published":
            if (
                not outbox.published_at
                or job.attempt_count != 1
                or outbox.attempts != 1
                or job.notification_count != 1
            ):
                raise Halt("audit_mismatch")
            return job.diagnosis_id
        return None


async def review(db, ident):
    from app.db.models import DiagnosisJob as Job
    from app.services.business_sources import load_sources
    from app.services.catalog_schema import load_catalog
    from app.services.field_cases import Adjudication, adjudication
    from app.services.incident_reviews import ReviewCommand, append_revision
    from app.services.pilot_acceptance import source_status

    route = load_sources(
        Path("/runtime/sources.json"),
        load_catalog(Path("/runtime/catalog.json")),
        check_tokens=False,
    )[plan.SOURCE]
    async with db.session_factory.begin() as session:
        job = await session.get(Job, ident)
        await append_revision(
            session,
            job,
            SimpleNamespace(user_id=1, display_name="sandbox"),
            ReviewCommand(
                version=0,
                attempt=1,
                publish=True,
                content={
                    "finding": "unknown",
                    "impact": "Local test endpoint unavailable",
                    "cause": "Controlled exercise",
                    "resolution": "Reset the local signal",
                },
            ),
        )
        result = await adjudication(
            session,
            job,
            SimpleNamespace(user_id=2, display_name="exercise"),
            Adjudication(version=0, review_version=1, attempt=1, reason="exercise"),
        )
        if result["reason"] != "exercise":
            raise Halt("review_mismatch")
    async with db.session_factory() as session:
        status = await source_status(session, route, datetime.now(UTC), 7)
        if not status["ready"] or len(status["services"]) != 1:
            raise Halt("review_incomplete")
        return status["services"][0]


async def cycle(db, report, clients, profile):
    async with httpx.AsyncClient(timeout=4, trust_env=False) as http:

        async def change(value):
            control = await http.post(
                f"http://checkout:9100/control/{value}",
                headers={"authorization": "Bearer " + ENV["LAB_CONTROL"]},
            )
            status = (await http.get("http://checkout:9100/checkout")).status_code
            if control.status_code != 204 or status != (200 if value else 503):
                raise Halt("unexpected_signal")
            return status

        async def reading(value):
            return (await metric(http))["value"] == value

        report["step"] = "identity"
        for t in profile.targets:
            await wait_for(lambda item=t: verified(clients[item.slot], item, profile))
        report["tls_verified"] = True
        report["step"] = "scrape"
        initial = await change(1)
        await wait_for(lambda: reading(1))
        report["step"] = "trigger"
        start = time.perf_counter()
        bad = await change(0)
        try:
            await wait_for(lambda: reading(0))
            report["step"] = "delivery"
            anchor = await wait_for(lambda: read_job(db, "firing"), seconds=105)
            elapsed = round((time.perf_counter() - start) * 1000, 3)
        finally:
            start = time.perf_counter()
            restored = await change(1)
        report["step"] = "resolve"
        await wait_for(lambda: reading(1))
        resolved = await wait_for(lambda: read_job(db, "resolved"))
        if anchor != resolved:
            raise Halt("resolution_mismatch")
        recovery = round((time.perf_counter() - start) * 1000, 3)
        report["step"] = "review"
        counts = await review(db, anchor)
        report["cycle"] = {
            "environment": "staging",
            "checkout_status": [initial, bad, restored],
            "scrapes": [1, 0, 1],
            "excluded_as_exercise": True,
            "attempts": 1,
            "failure_to_complete_ms": elapsed,
            "recovery_ms": recovery,
            **{k: counts[k] for k in ("jobs", "published", "completed", "resolved", "verified")},
        }
        return anchor


async def verified(client, target, profile):
    await targets.read(client, target, profile, "live", 5)
    return True


async def driver():
    from contextlib import AsyncExitStack
    from dataclasses import replace

    from app.db.session import database_manager as db

    schedule = plan.SCHEDULE
    members = [
        targets.Target(f"api-0{i}", "local", host, uid, f"api{i}")
        for i, (host, uid) in enumerate(
            zip(plan.ORIGINS, json.loads(ENV["LAB_UIDS"]), strict=True), 1
        )
    ]
    report = base_report(CONTAINERS, schedule, [{"slot": t.slot, "zone": t.zone} for t in members])
    report.update(step="prepare", cycle={}, tls_verified=False)
    now = datetime.now(UTC)
    profile = targets.Profile(
        members,
        plan.RELEASE,
        targets.Window(now, now + timedelta(minutes=9)),
        "",
        ENV["LAB_MARKER"],
        ENV["LAB_READER"],
    )
    context = ssl.create_default_context(cadata=ENV["LAB_CA"])

    def factory(t, timeout):
        return httpx.AsyncClient(
            base_url="https://" + t.host,
            verify=context,
            follow_redirects=False,
            trust_env=False,
            timeout=timeout,
        )

    try:
        async with AsyncExitStack() as stack:
            clients = {t.slot: await stack.enter_async_context(factory(t, 5)) for t in members}
            anchor = await cycle(db, report, clients, profile)
        report["step"] = "routing"
        await fleet.measure(report, schedule, replace(profile, anchor=anchor), factory)
        if report["passed"]:
            report["step"] = "complete"
    except Exception as exc:
        report.update(passed=False, stop_reason=failure(exc))
    finally:
        await db.close()
    print("OC-LAB:" + json.dumps(report, allow_nan=False), flush=True)


def main():
    if (
        Path.cwd() != Path("/lab")
        or ENV.get("LAB_MODE") != "private-container-v1"
        or ENV.get("REMEDIATION_MODE") != "off"
        or ENV.get("AUTH_ENABLED") != "true"
    ):
        raise SystemExit(2)
    os.umask(0o077)
    role = sys.argv[1]
    protected_file("LAB_CATALOG", "catalog.json")
    if role in ("api", "driver"):
        protected_file("LAB_SOURCES", "sources.json")
    if role not in ("checkout",):
        if not re.fullmatch(
            r"postgresql\+asyncpg://isolated:[0-9a-f]{64}@postgres:5432/oncall_sandbox",
            ENV["DATABASE_URL"],
        ):
            raise SystemExit(2)
    if role in ("publisher", "consumer", "init") and not re.fullmatch(
        r"amqp://isolated:[0-9a-f]{64}@rabbitmq:5672//", ENV["CELERY_BROKER_URL"]
    ):
        raise SystemExit(2)
    if role == "init":
        from alembic import command
        from alembic.config import Config

        from app.workers.queue_bootstrap import main as bootstrap

        command.upgrade(Config("alembic.ini"), "head")
        bootstrap()
    elif role == "publisher":
        from app.workers.outbox_publisher import run_forever

        asyncio.run(run_forever())
    elif role == "driver":
        asyncio.run(driver())
    else:
        {"consumer": consumer, "api": api, "checkout": checkout}[role]()


if __name__ == "__main__":
    main()
