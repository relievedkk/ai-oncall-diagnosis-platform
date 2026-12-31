"""Isolated local ASGI capacity child. Use python -m oncall_ops.capacity run."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from oncall_ops.capacity import (
    DATABASE,
    MODE,
    READ_MODE,
    ROUTES,
    SOURCE_MODE,
    Plan,
    evaluate_stage,
    isolated_url,
    read_settings,
    report_for,
    statistics,
)

PROBE_SOURCE = "staging-capacity"


class ProbeError(RuntimeError):
    """Only constant, operator-safe reason codes may cross the process boundary."""


def payload(service, index, start, resolved=False):
    alert = {
        "status": "resolved" if resolved else "firing",
        "labels": {
            "alertname": "SyntheticCapacity",
            "severity": "critical" if index % 5 == 0 else "warning",
            "service": service,
            "instance": f"unit-{index % 20}",
        },
        "fingerprint": f"{service}-{index}",
        "startsAt": start,
    }
    if resolved:
        alert["endsAt"] = datetime.now(UTC).isoformat()
    return {"receiver": "capacity-only", "status": alert["status"], "alerts": [alert]}


def validate_response(route, response, job_id, service):
    if response.status_code != (202 if route in ("firing", "duplicate", "resolved") else 200):
        raise ProbeError(f"http_{response.status_code}")
    data = response.json()
    if route == "workspace":
        if (
            data["total"] == 1
            and len(data["jobs"]) == 1
            and data["jobs"][0]["diagnosis_id"] == job_id
        ):
            return job_id
    elif route == "detail":
        if (
            data["diagnosis_id"] == job_id
            and data["service"] == service
            and data["status"] == "queued"
            and data["notification_count"] == 2
            and data["alert_status"] == "firing"
        ):
            return job_id
    elif data["accepted"] is True and data["received_alerts"] == 1:
        ids = data["diagnosis_ids"]
        if route == "firing" and len(ids) == 1 and re.fullmatch(r"diag-[0-9a-f]{16}", ids[0]):
            return ids[0]
        if route == "duplicate" and ids == [job_id]:
            return job_id
        if route == "resolved" and ids == []:
            return job_id
    raise ProbeError("contract_mismatch")


async def cycle(client, headers, service, index, timeout, observe):
    start = datetime.now(UTC).isoformat()
    job_id = None
    for route in ROUTES:
        clock = time.perf_counter()
        try:
            async with asyncio.timeout(timeout):
                if route == "workspace":
                    response = await client.get(
                        "/api/aiops/workspace",
                        params={"q": job_id, "limit": 1},
                        headers=headers["read"],
                    )
                elif route == "detail":
                    response = await client.get(
                        f"/api/aiops/jobs/{job_id}", headers=headers["read"]
                    )
                else:
                    response = await client.post(
                        f"/api/alerts/sources/{PROBE_SOURCE}"
                        if headers.get("business_source")
                        else "/api/alerts/webhook",
                        headers=headers["write"],
                        json=payload(service, index, start, route == "resolved"),
                    )
                job_id = validate_response(route, response, job_id, service)
            outcome = "ok"
        except ProbeError as exc:
            outcome = str(exc)
        except TimeoutError:
            outcome = "timeout"
        except (ValueError, KeyError, IndexError, TypeError):
            outcome = "contract_mismatch"
        except Exception:
            outcome = "transport_error"
        observe(route, (time.perf_counter() - clock) * 1000, outcome)
        if outcome != "ok":
            return False
    return True


READ_PATHS = {"workspace": "/api/aiops/workspace?limit=1", "jobs": "/api/aiops/jobs?limit=1"}


async def checked_read(client, route, headers):
    # Preflight carries no credential. The gateway must supply a deployment-specific
    # test marker on every response, including the public readiness handshake.
    request = client.build_request(
        "GET",
        "/live" if route == "live" else READ_PATHS[route],
        headers={"Accept-Encoding": "identity", "Cache-Control": "no-store"},
    )
    request.headers.pop("cookie", None)
    if route != "live":
        request.headers["Authorization"] = "Bearer " + headers["ONCALL_CAPACITY_READ_TOKEN"]
    response = await client.send(request, stream=True, follow_redirects=False)
    try:
        if response.status_code != 200:
            raise ProbeError(f"http_{response.status_code}")
        if not secrets.compare_digest(
            response.headers.get("X-Oncall-Capacity-Read", ""),
            headers["ONCALL_CAPACITY_READ_MARKER"],
        ):
            raise ProbeError("read_gateway_mismatch")
        if response.headers.get("content-encoding", "identity") != "identity":
            raise ProbeError("unexpected_encoding")
        body = bytearray()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > 131072:
                raise ProbeError("read_response_too_large")
            body.extend(chunk)
        if route != "live":
            data = json.loads(body)
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("jobs"), list)
                or len(data["jobs"]) > 1
                or (route == "workspace" and type(data.get("total")) is not int)
            ):
                raise ProbeError("contract_mismatch")
    finally:
        await response.aclose()


async def read_cycle(client, headers, timeout, observe):
    import httpx

    for route in READ_PATHS:
        clock = time.perf_counter()
        try:
            async with asyncio.timeout(timeout):
                await checked_read(client, route, headers)
            outcome = "ok"
        except ProbeError as exc:
            outcome = str(exc)
        except (TimeoutError, httpx.TimeoutException):
            outcome = "timeout"
        except (ValueError, TypeError, RecursionError):
            outcome = "contract_mismatch"
        except httpx.HTTPError:
            outcome = "transport_error"
        observe(route, (time.perf_counter() - clock) * 1000, outcome)
        if outcome != "ok":
            return False
    return True


async def run_stage(
    client, headers, service, plan, rate, seconds, audit, *, warmup=False, read_only=False
):
    # Open-loop arrivals. Never hide saturation by waiting for a free slot or
    # recovering missed arrivals in a burst.
    planned = rate * seconds
    active = set()
    samples = []
    failures = []
    completed = started = dropped = peak = 0
    scheduler_drops = concurrency_drops = 0
    max_lag_ms = 0.0
    aborted = None
    clock = asyncio.get_running_loop().time
    cpu_start = time.process_time()
    begin = clock()

    def observe(route, duration, code):
        nonlocal aborted
        samples.append((route, duration, code))
        if code != "ok":
            failures.append({"route": route, "code": code})
            if read_only or code in {
                "http_401",
                "http_403",
                "contract_mismatch",
                "transport_error",
            }:
                aborted = code
            elif len(failures) >= 3 and len(failures) * 100 > plan.max_error_pct * len(samples):
                aborted = "excess_failures"

    async def one(index):
        nonlocal completed
        if read_only:
            ok = await read_cycle(client, headers, plan.timeout_ms / 1000, observe)
        else:
            ok = await cycle(client, headers, service, index, plan.timeout_ms / 1000, observe)
        if ok:
            completed += 1

    async with asyncio.TaskGroup() as group:
        for index in range(planned):
            scheduled = begin + index / rate
            await asyncio.sleep(max(0, scheduled - clock()))
            if aborted:
                break
            lag = max(0.0, clock() - scheduled)
            max_lag_ms = max(max_lag_ms, lag * 1000)
            if lag >= 1 / rate or len(active) >= plan.workers:
                if lag >= 1 / rate:
                    scheduler_drops += 1
                else:
                    concurrency_drops += 1
                dropped += 1
                if dropped >= max(3, math_ceil_tenth(planned)):
                    aborted = "backpressure"
                    break
                continue
            task = group.create_task(one(index))
            active.add(task)
            task.add_done_callback(active.discard)
            peak = max(peak, len(active))
            started += 1
        if not aborted:
            await asyncio.sleep(max(0, begin + seconds - clock()))
    elapsed = max(0.000001, clock() - begin)
    cpu = time.process_time() - cpu_start
    stage = {
        "rate": rate,
        "planned": planned,
        "started": started,
        "completed": completed,
        "dropped": dropped,
        "scheduler_drops": scheduler_drops,
        "concurrency_drops": concurrency_drops,
        "max_lag_ms": round(max_lag_ms, 3),
        "unissued": planned - started - dropped,
        "aborted": aborted,
        "rps": round(len(samples) / elapsed, 3),
        "cycles_per_second": round(completed / elapsed, 3),
        "elapsed_s": round(elapsed, 4),
        "cpu_seconds": round(cpu, 4),
        "peak_in_flight": peak,
        "failures": failures[:10],
        "routes": {
            name: statistics([s for s in samples if s[0] == name])
            for name in (READ_PATHS if read_only else ROUTES)
        },
        **statistics(samples),
    }
    try:
        stage["audit"] = await audit(service, started, completed)
    except Exception:
        stage["audit"] = {
            "jobs": None,
            "notifications": None,
            "resolved": None,
            "pending": None,
            "valid": False,
        }
    stage["reasons"] = evaluate_stage(stage, plan, warmup=warmup)
    stage["passed"] = not stage["reasons"]
    return stage


def math_ceil_tenth(n):
    return (n + 9) // 10


async def audit_records(engine, service, started, completed, *, business_source=False):
    from sqlalchemy import select

    from app.config import config
    from app.db.models import DiagnosisJob as Job, OutboxEvent as Event

    query = (
        select(
            Job.diagnosis_id,
            Job.status,
            Job.severity,
            Job.alert_status,
            Job.resolved_at,
            Job.notification_count,
            Job.ingest_source,
            Job.ingest_environment,
            Job.ingest_revision,
            Event.status.label("delivery"),
            Event.queue_name,
            Event.event_type,
            Event.attempts,
        )
        .outerjoin(Event, Job.diagnosis_id == Event.diagnosis_id)
        .where(Job.service == service)
    )
    async with engine.connect() as conn:
        rows = (await conn.execute(query)).all()
    ids = {r.diagnosis_id for r in rows}
    valid = len(rows) == len(ids) == started == completed and all(
        r.status == "queued"
        and r.ingest_source == (PROBE_SOURCE if business_source else None)
        and r.ingest_environment == ("staging" if business_source else None)
        and (not business_source or re.fullmatch(r"[0-9a-f]{64}", r.ingest_revision or ""))
        and r.alert_status == "resolved"
        and r.resolved_at is not None
        and r.notification_count == 2
        and r.delivery == "pending"
        and r.attempts == 0
        and r.event_type == "diagnosis.requested"
        and r.queue_name
        == (
            config.celery_critical_queue
            if r.severity == "critical"
            else config.celery_default_queue
        )
        for r in rows
    )
    return {
        "jobs": len(ids),
        "notifications": sum(r.notification_count for r in rows),
        "resolved": sum(r.alert_status == "resolved" for r in rows),
        "pending": sum(r.delivery == "pending" for r in rows),
        "critical": sum(r.severity == "critical" for r in rows),
        "valid": valid,
    }


@asynccontextmanager
async def isolated_schema(url, report):
    from sqlalchemy import event, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.schema import CreateSchema, DropSchema

    from app.config import config
    from app.db.models import Base

    parsed = make_url(url)
    if (
        parsed.host != "127.0.0.1"
        or parsed.database != DATABASE
        or parsed.query
        or config.database_url != url
        or config.database_auto_create
        or config.remediation_mode != "off"
        or not config.auth_enabled
    ):
        raise ProbeError("unsafe_settings")
    schema = "capacity_" + report["run_id"]
    common = {
        "application_name": "capacity-local",
        "statement_timeout": "12000",
        "lock_timeout": "2000",
    }
    guard = create_async_engine(url, connect_args={"timeout": 5, "server_settings": common})
    pool_size = config.database_pool_size
    overflow = config.database_max_overflow
    engine = create_async_engine(
        url,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=overflow,
        connect_args={"timeout": 5, "server_settings": {**common, "search_path": schema}},
    )
    peak = 0

    @event.listens_for(engine.sync_engine, "checkout")
    def observe_pool(*args):
        nonlocal peak
        peak = max(peak, engine.pool.checkedout())

    try:
        async with guard.connect() as guard_conn:
            check = await guard_conn.execute(
                text("""
                SELECT current_database(),host(inet_server_addr()),
                       current_setting('server_version_num')::int / 10000,
                       pg_try_advisory_lock(77410351),
                       EXISTS (SELECT 1 FROM pg_namespace WHERE nspname LIKE 'capacity_%'),
                       EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname=current_database()
                               AND backend_type='client backend' AND pid<>pg_backend_pid())
            """)
            )
            db, host, version, locked, stale, occupied = check.one()
            if db != DATABASE or host != "127.0.0.1" or not locked or stale or occupied:
                raise ProbeError("database_busy_or_not_isolated")
            # Refuse even a correctly named database containing deployment state.
            empty = await guard_conn.scalar(
                text("""
                SELECT NOT EXISTS (SELECT 1 FROM public.diagnosis_jobs)
                   AND NOT EXISTS (SELECT 1 FROM public.outbox_events)
                   AND NOT EXISTS (SELECT 1 FROM public.users)
                   AND NOT EXISTS (SELECT 1 FROM public.chat_interactions)
            """)
            )
            if empty is not True:
                raise ProbeError("database_not_empty")
            revision = await guard_conn.scalar(
                text("SELECT version_num FROM public.alembic_version")
            )
            if not isinstance(revision, str) or not re.fullmatch("[A-Za-z0-9_.-]{1,64}", revision):
                raise ProbeError("unmigrated_database")
            report["environment"].update(
                postgres_major=version,
                pool_size=pool_size,
                max_overflow=overflow,
                migration=revision,
            )
            await guard_conn.execute(CreateSchema(schema))
            await guard_conn.commit()
            try:
                async with engine.begin() as conn:
                    if await conn.scalar(text("SELECT current_schema()")) != schema:
                        raise ProbeError("unexpected_search_path")
                    await conn.run_sync(Base.metadata.create_all)
                yield engine
            finally:
                report["peak_pool_connections"] = peak
                # Do not cascade into other schemas. Only remove our private objects.
                async with engine.begin() as conn:
                    if await conn.scalar(text("SELECT current_schema()")) != schema:
                        raise ProbeError("cleanup_scope_invalid")
                    await conn.run_sync(Base.metadata.drop_all)
                    await conn.execute(DropSchema(schema))
                report["cleanup_verified"] = not await guard_conn.scalar(
                    text("SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname=:schema)"),
                    {"schema": schema},
                )
    finally:
        await engine.dispose()
        await guard.dispose()


async def stages(client, headers, plan, report, audit, *, read_only=False):
    phases = [(rate, plan.seconds, False) for rate in plan.rates]
    if plan.warmup:
        phases.insert(0, (plan.rates[0], plan.warmup, True))
    for index, (rate, seconds, warmup) in enumerate(phases):
        if read_only:
            async with asyncio.timeout(plan.timeout_ms / 1000):
                await checked_read(client, "live", headers)
        stage = await run_stage(
            client,
            headers,
            f"capacity-{index}",
            plan,
            rate,
            seconds,
            audit,
            warmup=warmup,
            read_only=read_only,
        )
        if warmup:
            report["warmup"] = stage
        else:
            report["stages"].append(stage)
        if not stage["passed"]:
            report["stop_reason"] = ("warmup:" if warmup else "stage:") + stage["reasons"][0]
            break
        if not warmup:
            report["highest_passed_rate"] = rate


async def execute_read(plan, host, report):
    import httpx

    settings = read_settings(plan, host)
    report["cleanup_verified"] = True
    report["environment"]["target_id"] = hashlib.sha256(host.encode()).hexdigest()[:16]

    async def audit(service, started, completed):
        return {"valid": started == completed, "read_only": True}

    async with httpx.AsyncClient(
        base_url=settings["ONCALL_CAPACITY_READ_ORIGIN"],
        timeout=plan.timeout_ms / 1000,
        follow_redirects=False,
        trust_env=False,
        headers={"User-Agent": "OnCall-Capacity-Read/1"},
        limits=httpx.Limits(max_connections=plan.workers),
    ) as client:
        await stages(client, settings, plan, report, audit, read_only=True)
    report["passed"] = not report["stop_reason"] and len(report["stages"]) == len(plan.rates)


def prepare_source(plan, root):
    """Create only synthetic mappings and a fresh credential in the child temp directory."""
    services = {}
    for index in range(len(plan.rates) + int(bool(plan.warmup))):
        name = f"capacity-{index}"
        services[name] = {
            "owner": "capacity",
            "prometheus_job": name,
            "alert_rules": ["SyntheticCapacity"],
            "metrics": {"up": f'up{{job="{name}"}}'},
            "runbook": ["Isolated capacity test"],
        }
    token = secrets.token_hex(32)
    credential = root / "receiver.token"
    credential.write_text(token, encoding="ascii")
    source = {
        "environment": "staging",
        "mode": "live",
        "token_files": [str(credential)],
        "services": list(services),
    }
    (root / "catalog.json").write_text(json.dumps({"services": services}), encoding="utf8")
    (root / "sources.json").write_text(
        json.dumps({"sources": {PROBE_SOURCE: source}}), encoding="utf8"
    )
    return token


async def execute(plan, url, report, source_token=None):
    import httpx
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.api import alerts
    from app.config import config
    from app.core.auth import ApiKeyMiddleware
    from app.repositories.diagnosis import SQLAlchemyDiagnosisRepository
    from app.services.alert_diagnosis_service import AlertDiagnosisService

    async with isolated_schema(url, report) as engine:
        repository = SQLAlchemyDiagnosisRepository(
            async_sessionmaker(engine, expire_on_commit=False)
        )
        alerts.alert_diagnosis_service = AlertDiagnosisService(
            repository=repository, inline_worker=False
        )
        app = FastAPI()
        app.add_middleware(ApiKeyMiddleware)
        app.include_router(alerts.router, prefix="/api")
        headers = {
            "write": {"Authorization": f"Bearer {config.alertmanager_webhook_token}"},
            "read": {"X-API-Key": config.api_key},
        }
        use_source = report["mode"] == SOURCE_MODE
        if use_source:
            from app.api import business_sources

            business_sources.alert_diagnosis_service = alerts.alert_diagnosis_service
            app.include_router(business_sources.router, prefix="/api")
            headers["business_source"] = True
            headers["write"] = {"Authorization": f"Bearer {source_token}"}

        async def audit(service, started, completed):
            return await audit_records(
                engine, service, started, completed, business_source=use_source
            )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), trust_env=False, base_url="http://asgi.invalid"
        ) as client:
            await stages(client, headers, plan, report, audit)
    if not report["cleanup_verified"]:
        report["stop_reason"] = "cleanup_incomplete"
    report["passed"] = not report["stop_reason"] and len(report["stages"]) == len(plan.rates)


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--confirm-read":
        plan = Plan(**json.loads(sys.stdin.read(4096)))
        report = report_for(plan, READ_MODE)
        try:
            asyncio.run(execute_read(plan, sys.argv[2], report))
        except ProbeError as exc:
            report["stop_reason"] = str(exc)
        except (Exception, KeyboardInterrupt) as exc:
            report["stop_reason"] = "runtime_" + type(exc).__name__
        print("CAPACITY:" + json.dumps(report, allow_nan=False))
        return 0
    source = sys.argv[1:] == ["--confirm", DATABASE, "--business-source"]
    if not source and sys.argv[1:] != ["--confirm", DATABASE]:
        return 2
    plan = Plan(**json.loads(sys.stdin.read(4096)))
    url = isolated_url(os.getenv("DATABASE_URL", ""), os.getenv("TEST_DATABASE_URL", ""))
    report = report_for(plan, SOURCE_MODE if source else MODE)
    try:
        with tempfile.TemporaryDirectory(prefix="oncall-capacity-") as directory:
            os.chdir(directory)
            try:
                source_token = None
                if source:
                    source_token = prepare_source(plan, Path.cwd())
                else:
                    Path("catalog.json").write_text('{"services":{}}', encoding="utf8")
                os.environ.update(
                    AUTH_ENABLED="true",
                    DATABASE_AUTO_CREATE="false",
                    API_KEY=secrets.token_hex(32),
                    ALERTMANAGER_WEBHOOK_TOKEN=secrets.token_hex(32),
                    REMEDIATION_MODE="off",
                    REMEDIATION_ADAPTER="dry_run",
                    DASHSCOPE_API_KEY="inert-local-no-provider",
                    USAGE_DATA_ORIGIN="evaluation",
                    SERVICE_CATALOG_PATH="catalog.json",
                    BUSINESS_SOURCES_PATH="sources.json" if source else "",
                    LANGGRAPH_CHECKPOINT_ENABLED="false",
                )
                asyncio.run(execute(plan, url, report, source_token))
            finally:
                os.chdir(Path(__file__).resolve().parents[1])
    except ProbeError as exc:
        report["stop_reason"] = str(exc)
    except (Exception, KeyboardInterrupt) as exc:
        report["stop_reason"] = "runtime_" + type(exc).__name__
    print("CAPACITY:" + json.dumps(report, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
