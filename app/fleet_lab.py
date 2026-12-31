"""Private multiprocess lab. Only launched by oncall_ops.fleet, no deployed endpoints."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import socket
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx

from app import capacity_probe as probe
from app.core.fleet_identity import NONCE, FleetIdentityMiddleware
from oncall_ops.capacity import Plan, isolated_url
from oncall_ops.fleet_engine import INGRESS, LAB, Schedule, base_report, failure, record, run_phase
from oncall_ops.fleet_targets import Halt, validate_headers

CODE = Path(__file__).resolve().parents[1]
RELEASE = "local-fleet-v1"


def lab_url():
    return isolated_url(os.getenv("DATABASE_URL", ""), os.getenv("TEST_DATABASE_URL", ""))


async def serve():
    """Spawn a real independent ASGI process, but expose only the routes under measurement."""
    import uvicorn
    from fastapi import FastAPI
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.api import alerts, business_sources, metrics
    from app.config import config
    from app.core.auth import ApiKeyMiddleware
    from app.repositories.diagnosis import SQLAlchemyDiagnosisRepository
    from app.services.alert_diagnosis_service import AlertDiagnosisService

    schema = os.environ["LAB_SCHEMA"]
    url = lab_url()
    if (
        not re.fullmatch("capacity_[0-9a-f]{32}", schema)
        or config.database_url != url
        or not config.auth_enabled
        or config.database_auto_create
        or config.remediation_mode != "off"
    ):
        raise Halt("unsafe_settings")
    engine = create_async_engine(
        url,
        pool_pre_ping=True,
        pool_size=4,
        max_overflow=4,
        connect_args={
            "timeout": 5,
            "server_settings": {
                "search_path": schema,
                "statement_timeout": "10000",
                "lock_timeout": "2000",
            },
        },
    )
    sock = socket.socket()
    try:
        async with engine.connect() as connection:
            if await connection.scalar(text("SELECT current_schema()")) != schema:
                raise Halt("invalid_schema")
        repo = SQLAlchemyDiagnosisRepository(async_sessionmaker(engine, expire_on_commit=False))
        alerts.alert_diagnosis_service = business_sources.alert_diagnosis_service = (
            AlertDiagnosisService(repository=repo, inline_worker=False)
        )
        app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
        app.add_middleware(ApiKeyMiddleware)
        app.add_middleware(FleetIdentityMiddleware)
        app.include_router(alerts.router, prefix="/api")
        app.include_router(business_sources.router, prefix="/api")
        app.include_router(metrics.router)

        @app.get("/live")
        async def live():
            return {"status": "alive"}

        sock.bind(("127.0.0.1", int(os.getenv("LAB_PORT", "0"))))
        sock.listen()
        config_server = uvicorn.Config(
            app,
            access_log=False,
            log_level="critical",
            server_header=False,
            lifespan="off",
            timeout_graceful_shutdown=4,
            ws="none",
            proxy_headers=False,
        )
        server = uvicorn.Server(config_server)

        def stop():
            sys.stdin.buffer.read(1)
            server.should_exit = True

        threading.Thread(target=stop, daemon=True).start()
        print(f"LAB-PORT:{sock.getsockname()[1]}", flush=True)
        await server.serve(sockets=[sock])
    finally:
        sock.close()
        await engine.dispose()


class Instance:
    def __init__(self, slot, schema):
        self.slot = slot
        self.schema = schema
        self.port = 0
        self.uid = None
        self.client = None
        self.proc = None

    async def live(self):
        nonce = uuid4().hex
        response = await self.client.get("/live", headers={NONCE: nonce})
        validate_headers(response, self.uid, RELEASE, nonce, None)
        if response.json().get("status") != "alive":
            raise Halt("invalid_instance")

    async def start(self):
        self.uid = str(uuid4())
        env = dict(
            os.environ,
            LAB_SCHEMA=self.schema,
            LAB_PORT=str(self.port),
            PYTHONPATH=str(CODE),
            ONCALL_PROBE_POD_UID=self.uid,
            ONCALL_PROBE_RELEASE=RELEASE,
        )
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-B",
            "-m",
            "app.fleet_lab",
            "serve",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )
        async with asyncio.timeout(65):
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    raise Halt("instance_start")
                if line.startswith(b"LAB-PORT:"):
                    self.port = int(line.split(b":")[1])
                    break
            self.client = httpx.AsyncClient(
                base_url=self.origin, trust_env=False, follow_redirects=False, timeout=10
            )
            await self.live()

    @property
    def origin(self):
        return f"http://127.0.0.1:{self.port}"

    async def close(self):
        if self.client:
            await self.client.aclose()
            self.client = None
        if self.proc and self.proc.returncode is None:
            self.proc.stdin.close()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=8)
            except TimeoutError:
                self.proc.kill()
                await self.proc.wait()


async def local_cycle(instances, token, service, slot, peer, i, request):
    """Mutate through A, replay through B, resolve through A, observe recovery through B."""
    start = datetime.now(UTC).isoformat()
    key = None

    async def step(target, route):
        client = instances[target].client
        read_headers = {"X-API-Key": os.environ["API_KEY"]}
        if route == "workspace":
            response = await client.get(
                "/api/aiops/workspace", params={"q": key, "limit": 1}, headers=read_headers
            )
        elif route in ("detail", "verify"):
            response = await client.get("/api/aiops/jobs/" + key, headers=read_headers)
            if route == "verify":
                data = response.json()
                if (
                    response.status_code != 200
                    or data.get("diagnosis_id") != key
                    or data.get("alert_status") != "resolved"
                    or data.get("notification_count") != 2
                    or data.get("service") != service
                ):
                    raise Halt("resolution_mismatch")
                return key
        else:
            item = probe.payload(service, i, start, route == "resolved")
            item["alerts"][0]["labels"].update(environment="staging", oncall_route="diagnosis")
            response = await client.post(
                "/api/alerts/sources/" + probe.PROBE_SOURCE,
                json=item,
                headers={"Authorization": f"Bearer {token}"},
            )
            if response.status_code == 202 and response.json().get("mode") != "live":
                raise Halt("receiver_mismatch")
        return probe.validate_response(route, response, key, service)

    for target, route in [
        (slot, "firing"),
        (peer, "duplicate"),
        (slot, "workspace"),
        (peer, "detail"),
        (slot, "resolved"),
        (peer, "verify"),
    ]:
        key = await request(target, route, lambda t=target, r=route: step(t, r))
    return key


async def phases(report, plan, instances, token, engine):
    slots = list(instances)
    victim = instances[slots[plan.withdraw - 1]]
    former = victim.uid
    anchor = None

    async def direct(_slot, _route, op):
        return await op()

    # A separate control cycle must still be visible after the process is replaced.
    anchor = await local_cycle(instances, token, "capacity-4", slots[0], slots[1], 0, direct)
    control = await probe.audit_records(engine, "capacity-4", 1, 1, business_source=True)
    if not control["valid"]:
        raise Halt("control_audit")
    for seq, (name, active, seconds) in enumerate(plan.phases(slots)):
        if name == "withdrawn":
            await victim.close()
            report["process_stopped"] = victim.proc.returncode == 0
            if not report["process_stopped"]:
                raise Halt("stop_not_verified")
        if name == "recovered":
            begin = time.perf_counter()
            await victim.start()
            report["restart_ms"] = round((time.perf_counter() - begin) * 1000, 3)
            report["instance_replaced"] = victim.uid != former
            if not report["instance_replaced"]:
                raise Halt("instance_not_replaced")
        for slot in active:
            pod = instances[slot]
            await pod.live()
            response = await pod.client.get(
                "/api/aiops/jobs/" + anchor, headers={"X-API-Key": os.environ["API_KEY"]}
            )
            if (
                response.status_code != 200
                or response.json().get("alert_status") != "resolved"
                or response.json().get("diagnosis_id") != anchor
            ):
                raise Halt("anchor_mismatch")
        service = f"capacity-{seq}"

        async def perform(slot, peer, i, request, service=service):
            await local_cycle(instances, token, service, slot, peer, i, request)

        async def audit(started, completed, service=service):
            return await probe.audit_records(
                engine, service, started, completed, business_source=True
            )

        step = await run_phase(name, active, seconds, plan, perform, audit)
        step["anchor_nodes"] = len(active)
        if not record(report, step):
            return


async def demo(report, plan, token, programs):
    async with probe.isolated_schema(lab_url(), report) as engine:
        report["environment"].update(api_pool_size=4, api_overflow=4)
        instances = {
            t["slot"]: Instance(t["slot"], "capacity_" + report["run_id"])
            for t in report["topology"]
        }
        try:
            results = await asyncio.gather(
                *(p.start() for p in instances.values()), return_exceptions=True
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            if len({p.proc.pid for p in instances.values()}) != len(instances):
                raise Halt("not_independent_processes")
            report["distinct_processes"] = len(instances)
            if report["mode"] == INGRESS:
                from app.ingress_drill import exercise

                await exercise(report, instances, engine, programs)
            else:
                await phases(report, plan, instances, token, engine)
        finally:
            await asyncio.gather(*(p.close() for p in instances.values()))
    if not report["cleanup_verified"]:
        raise Halt("cleanup")
    report["passed"] = report["stop_reason"] is None


def run():
    # The parent never passes through any deployment settings.
    if sys.argv[1:] != ["--confirm", "oncall_capacity"]:
        return 2
    lab_url()
    raw = json.loads(sys.stdin.read(16384))
    n = raw["count"]
    mode = raw["mode"]
    if mode == LAB:
        plan = Schedule(**raw["plan"])
        plan.validate(mode, n)
    elif mode == INGRESS and n == 2:
        plan = None
    else:
        return 2
    topology = [{"slot": f"api-{i + 1:02}", "zone": "local"} for i in range(n)]
    report = base_report(mode, plan, topology)
    try:
        with tempfile.TemporaryDirectory(prefix="oncall-fleet-") as folder:
            os.chdir(folder)
            try:
                token = probe.prepare_source(Plan([1, 2, 3, 4]), Path.cwd())
                os.environ.update(
                    AUTH_ENABLED="true",
                    DATABASE_AUTO_CREATE="false",
                    API_KEY=secrets.token_hex(32),
                    ALERTMANAGER_WEBHOOK_TOKEN=secrets.token_hex(32),
                    BUSINESS_SOURCES_PATH="sources.json",
                    SERVICE_CATALOG_PATH="catalog.json",
                    REMEDIATION_MODE="off",
                    REMEDIATION_ADAPTER="dry_run",
                    USAGE_DATA_ORIGIN="evaluation",
                    LANGGRAPH_CHECKPOINT_ENABLED="false",
                    DASHSCOPE_API_KEY="local-inert-provider",
                )
                # Only this controller runs subprocesses. Its database driver is asyncpg.
                factory = asyncio.ProactorEventLoop if sys.platform == "win32" else None
                with asyncio.Runner(loop_factory=factory) as runner:
                    runner.run(demo(report, plan, token, raw.get("programs")))
            finally:
                os.chdir(CODE)
    except (Exception, KeyboardInterrupt) as error:
        report["passed"] = False
        report["stop_reason"] = failure(error)
    print("FLEET:" + json.dumps(report, allow_nan=False))
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["serve"]:
        asyncio.run(serve())
    else:
        raise SystemExit(run())
