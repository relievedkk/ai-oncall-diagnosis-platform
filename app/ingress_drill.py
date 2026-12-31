"""Exercise the real local scrape -> rule -> Alertmanager -> receiver -> recovery path."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import time
from contextlib import AsyncExitStack
from pathlib import Path

import httpx

from app.capacity_probe import PROBE_SOURCE
from app.services.business_sources import load_sources
from app.services.catalog_schema import load_catalog
from oncall_ops.fleet_targets import Halt
from oncall_ops.onboarding import sender


def _port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _settings(collector, am_port, receiver):
    current = Path.cwd()
    routes = load_sources(current / "sources.json", load_catalog(current / "catalog.json"))
    route = routes[PROBE_SOURCE]
    secret_file = current / "metrics.token"
    secret_file.write_text(os.environ["API_KEY"], encoding="ascii")
    config = sender(route, receiver.origin, str(current / "receiver.token"), local=True)
    rules = {
        "groups": [
            {
                "name": "isolated-api",
                "rules": [
                    {
                        "alert": "SyntheticCapacity",
                        "expr": 'up{job="capacity-0"} == 0',
                        "for": "2s",
                        "labels": {
                            "oncall_route": "diagnosis",
                            "environment": "staging",
                            "severity": "warning",
                            "service": "capacity-0",
                        },
                        "annotations": {"summary": "Isolated API endpoint is unavailable"},
                    }
                ],
            }
        ]
    }
    prom = {
        "global": {"scrape_interval": "1s", "scrape_timeout": "900ms", "evaluation_interval": "1s"},
        "rule_files": ["lab.rules.yml"],
        "alerting": {
            "alertmanagers": [{"static_configs": [{"targets": [f"127.0.0.1:{am_port}"]}]}]
        },
        "scrape_configs": [
            {
                "job_name": "capacity-0",
                "static_configs": [{"targets": [f"127.0.0.1:{collector.port}"]}],
                "authorization": {"type": "Bearer", "credentials_file": str(secret_file)},
                "follow_redirects": False,
            }
        ],
    }
    for filename, data in [
        ("alertmanager.yml", config),
        ("prometheus.yml", prom),
        ("lab.rules.yml", rules),
    ]:
        Path(filename).write_text(json.dumps(data), encoding="utf8")
    return route


async def _stop(proc):
    if proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except TimeoutError:
            proc.kill()
            await proc.wait()


async def _exec(program, *args):
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in ("SYSTEMROOT", "WINDIR", "PATH", "LANG", "TEMP", "TMP", "TMPDIR")
    }
    return await asyncio.create_subprocess_exec(
        program,
        *args,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )


async def _check(program, *args):
    proc = await _exec(program, *args)
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        if proc.returncode:
            raise Halt("config_rejected")
        match = re.search(rb"version ([0-9.]+)", output)
        return match[1].decode() if match else "checked"
    finally:
        await _stop(proc)


async def _boot(stack, client, program, port, *flags):
    proc = await _exec(
        program, "--web.listen-address=127.0.0.1:" + str(port), "--log.level=error", *flags
    )
    stack.push_async_callback(_stop, proc)
    async with asyncio.timeout(35):
        while True:
            if proc.returncode is not None:
                raise Halt("monitor_start")
            try:
                response = await client.get(f"http://127.0.0.1:{port}/-/ready")
                if response.status_code == 200:
                    return proc
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)


async def _reading(client, port, expected):
    async with asyncio.timeout(60):
        while True:
            response = await client.get(
                f"http://127.0.0.1:{port}/api/v1/query", params={"query": 'up{job="capacity-0"}'}
            )
            if response.status_code == 200:
                rows = response.json()["data"]["result"]
                if len(rows) == 1 and rows[0]["value"][1] == str(expected):
                    return
            await asyncio.sleep(0.25)


async def _wait_job(engine, route, status):
    from sqlalchemy import select

    from app.db.models import DiagnosisJob as Job, OutboxEvent as Event

    query = select(
        Job.diagnosis_id,
        Job.ingest_source,
        Job.ingest_environment,
        Job.status,
        Job.ingest_revision,
        Job.service,
        Job.alert_name,
        Job.alert_status,
        Job.resolved_at,
        Job.notification_count,
        Event.status.label("delivery"),
        Event.attempts,
        Event.event_type,
        Job.alert_payload["catalog_binding"].as_string().label("binding"),
    ).outerjoin(Event, Job.diagnosis_id == Event.diagnosis_id)
    async with asyncio.timeout(65):
        while True:
            async with engine.connect() as conn:
                rows = (await conn.execute(query)).all()
            if len(rows) > 1:
                raise Halt("duplicate_cycle")
            if rows and rows[0].alert_status == status:
                r = rows[0]
                if (
                    r.ingest_source != route.binding.name
                    or r.ingest_environment != "staging"
                    or r.service != "capacity-0"
                    or r.alert_name != "SyntheticCapacity"
                    or r.status != "queued"
                    or r.binding != route.binding.mappings["capacity-0"]
                    or r.ingest_revision != route.binding.revision
                    or r.event_type != "diagnosis.requested"
                    or r.delivery != "pending"
                    or r.attempts != 0
                    or (r.resolved_at is not None) != (status == "resolved")
                ):
                    raise Halt("audit_mismatch")
                return r
            await asyncio.sleep(0.25)


async def exercise(report, instances, engine, programs):
    collector, receiver = instances.values()
    report["step"] = "configuration"
    am = _port()
    route = _settings(collector, am, receiver)
    await _check(programs["amtool"], "check-config", "alertmanager.yml")
    await _check(programs["promtool"], "check", "config", "prometheus.yml")
    report["environment"].update(
        prometheus=await _check(programs["prometheus"], "--version"),
        alertmanager=await _check(programs["alertmanager"], "--version"),
    )
    report["receiver"] = {
        "source": route.binding.name,
        "revision": route.binding.revision,
        "environment": "staging",
    }
    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(
            httpx.AsyncClient(trust_env=False, timeout=4, follow_redirects=False)
        )
        report["step"] = "start"
        alert_proc = await _boot(
            stack,
            client,
            programs["alertmanager"],
            am,
            "--cluster.listen-address=",
            "--storage.path=am-data",
            "--config.file=alertmanager.yml",
        )
        prom = _port()
        prom_proc = await _boot(
            stack,
            client,
            programs["prometheus"],
            prom,
            "--storage.tsdb.path=prom-data",
            "--config.file=prometheus.yml",
        )
        report["step"] = "scrape"
        await _reading(client, prom, 1)
        report["step"] = "withdraw"
        await collector.close()
        if collector.proc.returncode != 0:
            raise Halt("stop_not_verified")
        start = time.perf_counter()
        await _reading(client, prom, 0)
        report["step"] = "firing"
        firing = await _wait_job(engine, route, "firing")
        report["to_firing_ms"] = round((time.perf_counter() - start) * 1000, 3)
        report["step"] = "restart"
        await collector.start()
        await _reading(client, prom, 1)
        report["step"] = "resolved"
        start = time.perf_counter()
        resolved = await _wait_job(engine, route, "resolved")
        report["to_resolved_ms"] = round((time.perf_counter() - start) * 1000, 3)
        if resolved.diagnosis_id != firing.diagnosis_id or any(
            p.returncode is not None for p in [alert_proc, prom_proc]
        ):
            raise Halt("resolution_mismatch")
        report["audit"] = {
            "jobs": 1,
            "notifications": resolved.notification_count,
            "pending": 1,
            "resolved": 1,
            "scrapes": [1, 0, 1],
            "matching_job": True,
            "valid": True,
        }
        report["step"] = "complete"
