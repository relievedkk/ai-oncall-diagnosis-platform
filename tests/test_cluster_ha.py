"""Offline placement, pod lifecycle and failover exercises. Never contacts a cluster."""

import asyncio
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from oncall_ops import cluster, pod

ROOT = Path(__file__).resolve().parents[1] / "deploy" / "ha"
CONFIG = ROOT / "cluster.example.json"
NODES = ROOT / "nodes.example.json"


def sample():
    cfg = cluster.Cluster.model_validate(cluster.read(CONFIG))
    nodes = cluster.read(NODES)
    for index, node in enumerate(nodes["items"]):
        node["metadata"]["name"] = f"host-{index}"
    return cfg, nodes


@pytest.mark.parametrize(
    "mutation",
    ["single", "shared", "same-secret", "plaintext", "mutable", "registry-port", "unknown"],
)
def test_reject_unsafe_config(mutation):
    raw = cluster.read(CONFIG)
    if mutation == "single":
        raw["replicas"]["publisher"] = 1
    elif mutation == "shared":
        raw["failureDomains"]["rabbitmq"] = ["a", "b", "b"]
    elif mutation == "same-secret":
        raw["migrationSecret"] = raw["runtimeSecret"]
    elif mutation == "plaintext":
        raw["managementURL"] = "http://user:password@example.com"
    elif mutation == "mutable":
        raw["image"] = "registry.example.com/repo:latest"
    elif mutation == "registry-port":
        raw["image"] = "registry.example.com:99999/repo@sha256:" + "1" * 64
    elif mutation == "unknown":
        raw["databasePassword"] = "must-not-pass"
    with pytest.raises(ValidationError):
        cluster.Cluster.model_validate(raw)


@pytest.mark.parametrize(
    "fault", ["taint", "not-ready", "cordoned", "same-host", "same-zone", "surge"]
)
def test_placement_refuses_single_domain_or_unschedulable_nodes(fault):
    cfg, nodes = sample()
    node = nodes["items"][0]
    if fault == "taint":
        node["spec"] = {"taints": [{"effect": "NoSchedule"}]}
    elif fault == "not-ready":
        node["status"]["conditions"][0]["status"] = "False"
    elif fault == "cordoned":
        node["spec"] = {"unschedulable": True}
    elif fault == "same-host":
        node["metadata"]["labels"][cluster.HOST] = "node-b"
    elif fault == "same-zone":
        node["metadata"]["labels"][cluster.ZONE] = "zone-b"
    elif fault == "surge":
        cfg.replicas["critical"] = 3
    with pytest.raises(ValueError):
        cluster.preflight(cfg, nodes)


def test_optional_business_sources_mounted_only_in_api():
    cfg, _ = sample()
    assert "business-sources" not in str(cluster.render(cfg, "runtime"))
    for reserved in (cfg.migrationSecret, cfg.runtimeSecret, "bad/name"):
        with pytest.raises(ValidationError):
            cluster.Cluster.model_validate({**cfg.model_dump(), "businessSourcesSecret": reserved})
    cfg = cluster.Cluster.model_validate(
        {**cfg.model_dump(), "businessSourcesSecret": "receiver-credentials-v1"}
    )
    assert cfg.businessSourcesSecret not in str(cluster.render(cfg, "bootstrap"))
    for item in cluster.render(cfg, "runtime")["items"]:
        if item["kind"] != "Deployment":
            continue
        spec = item["spec"]["template"]["spec"]
        role = item["metadata"]["labels"][cluster.COMPONENT]
        if role != "api":
            assert cfg.businessSourcesSecret not in str(spec)
            assert "business-sources" not in str(spec)
            continue
        assert "business-sources" not in str(spec.get("initContainers"))
        container = spec["containers"][0]
        env = {key["name"]: key.get("value") for key in container["env"]}
        assert env["BUSINESS_SOURCES_PATH"] == "/etc/oncall-sources/business_sources.json"
        volume = next(v for v in spec["volumes"] if v["name"] == "business-sources")
        assert volume["secret"] == {"secretName": cfg.businessSourcesSecret, "defaultMode": 0o440}
        mount = next(v for v in container["volumeMounts"] if v["name"] == "business-sources")
        assert mount["readOnly"] and mount["mountPath"] == "/etc/oncall-sources"


def test_render_offline_with_credential_isolation(tmp_path):
    args = [
        "render",
        str(CONFIG),
        str(NODES),
        "--stage",
        "runtime",
        "--out",
        str(tmp_path / "runtime.json"),
    ]
    assert cluster.main(args) == 2  # example explicitly blocked by default
    assert cluster.main([*args, "--preview"]) == 0
    assert cluster.main([*args, "--preview"]) == 2  # never overwrite release artifacts
    cfg, _ = sample()
    runtime = cluster.read(tmp_path / "runtime.json")
    assert runtime == cluster.render(cfg, "runtime")
    kinds = [r["kind"] for r in runtime["items"]]
    assert kinds.count("PodDisruptionBudget") == kinds.count("Deployment") == 5
    assert kinds.count("Service") == 1
    for obj in runtime["items"]:
        if obj["kind"] != "Deployment":
            continue
        dep = obj["spec"]
        assert dep["strategy"]["rollingUpdate"] == {"maxUnavailable": 0, "maxSurge": 1}
        assert dep["replicas"] >= 2 and dep["minReadySeconds"] > 0
        spec = dep["template"]["spec"]
        role = obj["metadata"]["labels"][cluster.COMPONENT]
        spread = spec["topologySpreadConstraints"][0]
        assert spread["minDomains"] >= 2
        assert spread["labelSelector"] == dep["selector"]
        anti = spec["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]
        assert anti == [{"topologyKey": cluster.HOST, "labelSelector": dep["selector"]}]
        assert not spec["automountServiceAccountToken"]
        volumes = {v["name"] for v in spec["volumes"]}
        for c in spec["containers"] + spec.get("initContainers", []):
            assert c["image"] == cfg.image
            assert c["securityContext"]["readOnlyRootFilesystem"]
            assert {m["name"] for m in c["volumeMounts"]} <= volumes
            assert c["startupProbe"] and c["readinessProbe"]
            keys = {e["name"] for e in c["env"] if "valueFrom" in e}
            if c["name"] == "monitor":
                assert not keys and c["restartPolicy"] == "Always"
            if c["name"] in {"publisher", "remediation"}:
                assert keys == {"DATABASE_URL", "CELERY_BROKER_URL"}
        if role in cluster.QUEUES:
            assert spec["terminationGracePeriodSeconds"] > 1800
            assert "--queues=" + cluster.QUEUES[role] in spec["containers"][0]["command"]
        if role == "api":
            assert "uploads" in volumes
            assert cfg.runtimeSecret not in str(spec["containers"][0]["readinessProbe"])
            assert spec["containers"][0]["lifecycle"]["preStop"]["exec"]["command"][-1] == "drain"
    assert cfg.migrationSecret not in str(runtime)
    job = cluster.render(cfg, "bootstrap")["items"][0]
    startup = job["spec"]["template"]["spec"]
    assert [c["name"] for c in startup["initContainers"]] == ["migrate", "queues"]
    assert cfg.migrationSecret in str(startup["initContainers"][0])
    assert cfg.migrationSecret not in str(startup["containers"])


def test_runtime_prometheus_origin_matches_every_direct_reader_and_sidecar():
    cfg, _ = sample()
    cfg.prometheusURL = "https://prometheus.example.invalid/team"
    readers = []
    for obj in cluster.render(cfg, "runtime")["items"]:
        if obj["kind"] != "Deployment":
            continue
        spec = obj["spec"]["template"]["spec"]
        for container in spec["containers"] + spec.get("initContainers", []):
            env = {e["name"]: e.get("value") for e in container["env"]}
            if "PROMETHEUS_BASE_URL" in env:
                assert env["PROMETHEUS_BASE_URL"] == cfg.prometheusURL
                readers.append(container["name"])
    assert sorted(readers) == ["api", "critical", "default", "monitor", "monitor", "monitor"]


def test_audit_detects_loss_and_validates_replacement():
    cfg, nodes = sample()
    pods = {"kind": "PodList", "items": []}
    for obj in cluster.render(cfg, "runtime")["items"]:
        if obj["kind"] != "Deployment":
            continue
        template = obj["spec"]["template"]
        for n in range(2):
            pods["items"].append(
                {
                    "metadata": {**template["metadata"], "namespace": cfg.namespace},
                    "spec": {**template["spec"], "nodeName": f"host-{n}"},
                    "status": {"conditions": [{"type": "Ready", "status": "True"}]},
                }
            )
    assert len(cluster.audit(cfg, nodes, pods)) == 5
    api = next(p for p in pods["items"] if p["metadata"]["labels"][cluster.COMPONENT] == "api")
    sidecar = api["spec"].pop("initContainers")
    with pytest.raises(ValueError, match="monitor"):
        cluster.audit(cfg, nodes, pods)
    api["spec"]["initContainers"] = [{**sidecar[0], "image": "registry.invalid/old:latest"}]
    with pytest.raises(ValueError, match="monitor"):
        cluster.audit(cfg, nodes, pods)
    api["spec"]["initContainers"] = sidecar
    failed = pods["items"][0]
    failed["status"]["conditions"][0]["status"] = "False"
    with pytest.raises(ValueError):
        cluster.audit(cfg, nodes, pods)
    failed["status"]["conditions"][0]["status"] = "True"
    failed["spec"]["nodeName"] = "host-1"
    with pytest.raises(ValueError):
        cluster.audit(cfg, nodes, pods)
    failed["spec"]["nodeName"] = "host-2"
    assert len(cluster.audit(cfg, nodes, pods)) == 5


async def test_drain_leaves_inflight_alive_and_refuses_new_work(monkeypatch, tmp_path):
    from app.api import health
    from app.core.maintenance import MaintenanceController, MaintenanceMiddleware

    drain = tmp_path / "drain"
    monkeypatch.setenv("ONCALL_DRAIN_FILE", str(drain))
    monkeypatch.setattr(health.milvus_manager, "health_check", lambda: True)
    monkeypatch.setattr(health.database_manager, "health_check", AsyncMock(return_value=True))
    queues = {name: {"consumers": 1} for name in cluster.QUEUES.values()}
    monkeypatch.setattr(health.queue_observer, "rabbitmq_queues", AsyncMock(return_value=queues))
    controller = MaintenanceController(None, "test")
    app = FastAPI()
    app.include_router(health.router)
    app.add_middleware(MaintenanceMiddleware, controller=controller)
    started = asyncio.Event()
    done = asyncio.Event()

    @app.post("/api/admit")
    async def admit():
        started.set()
        await done.wait()
        return {"done": True}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (await client.get("/ready")).status_code == 200
        request = asyncio.create_task(client.post("/api/admit"))
        await asyncio.wait_for(started.wait(), timeout=3)
        try:
            with monkeypatch.context() as local:
                local.setattr(pod.time, "sleep", Mock())
                assert pod.check("drain")
            assert (await client.get("/live")).status_code == 200
            assert (await client.get("/ready")).json()["data"]["status"] == "draining"
            assert (await client.get("/health")).status_code == 503
            blocked = await asyncio.wait_for(client.post("/api/admit"), timeout=2)
            assert blocked.status_code == 503 and blocked.headers["Retry-After"] == "5"
            assert controller.active_requests == 1
        finally:
            done.set()
            assert (await request).status_code == 200
        assert controller.active_requests == 0
        monkeypatch.setenv("ONCALL_DRAIN_FILE", str(tmp_path / "replacement"))
        assert (await client.post("/api/admit")).status_code == 200
        queues["diagnosis.critical"]["consumers"] = 0
        assert (await client.get("/ready")).status_code == 503
        queues["diagnosis.critical"]["consumers"] = 1
        assert (await client.get("/ready")).status_code == 200


async def test_demoted_primary_is_evicted_and_next_writer_recovers(monkeypatch):
    from app.db.session import database_manager

    state = iter([False, True])

    @asynccontextmanager
    async def connect():
        async def scalar(query):
            assert "pg_is_in_recovery" in str(query) and "transaction_read_only" in str(query)
            return next(state)

        yield Mock(scalar=scalar)

    engine = Mock(connect=connect, dispose=AsyncMock())
    monkeypatch.setattr(database_manager, "engine", engine)
    assert not await database_manager.health_check()
    engine.dispose.assert_awaited_once()
    assert await database_manager.health_check()


def test_pod_exit_does_not_unload_collection(monkeypatch, tmp_path):
    from app.core import milvus_client

    monkeypatch.setenv("ONCALL_POD_STATE", str(tmp_path))
    monkeypatch.setattr(milvus_client.connections, "has_connection", lambda alias: False)
    manager = milvus_client.MilvusClientManager()
    collection = Mock()
    manager._collection = collection
    manager.close()
    collection.release.assert_not_called()
    assert manager._collection is None


def test_worker_stale_heartbeat_and_termination(monkeypatch, tmp_path):
    from oncall_ops import worker_health

    monkeypatch.setenv("ONCALL_POD_STATE", str(tmp_path))
    worker_health.starting()
    worker_health.heartbeat()
    assert not pod.check("worker")
    worker_health.ready()
    assert pod.check("worker")
    old = time.time() - 60
    os.utime(tmp_path / "heartbeat", (old, old))
    assert not pod.check("worker")
    worker_health.heartbeat()
    assert pod.check("worker")
    worker_health.draining()
    worker_health.heartbeat()
    assert not pod.check("worker")


async def test_publisher_exits_after_inflight_batch(monkeypatch, tmp_path):
    from app.workers import outbox_publisher as publisher

    monkeypatch.setenv("ONCALL_POD_STATE", str(tmp_path))
    loop = asyncio.get_running_loop()
    register = Mock()
    monkeypatch.setattr(loop, "add_signal_handler", register)
    monkeypatch.setattr(loop, "remove_signal_handler", Mock())
    database = AsyncMock()
    monkeypatch.setattr(publisher, "database_manager", database)
    monkeypatch.setattr(
        publisher.diagnosis_repository, "recover_stalled", AsyncMock(return_value=0)
    )
    calls = []

    async def publish(owner):
        calls.append(owner)
        if len(calls) == 2:
            assert pod.check("publisher") and pod.check("publisher-live")
            register.call_args.args[1]()  # injected SIGTERM callback while publishing
            await asyncio.sleep(0)
            database.close.assert_not_awaited()
        return 1

    monkeypatch.setattr(publisher, "publish_once", publish)
    await asyncio.wait_for(publisher.run_forever(), timeout=3)
    database.close.assert_awaited_once()
    assert len(calls) == 2 and calls[0] == calls[1]
    assert not pod.check("publisher")


async def test_platform_burn_alert_receives_real_api_route_label():
    from fastapi.responses import JSONResponse

    from app.core.metrics import HTTP_REQUESTS, prometheus_http_middleware

    app = FastAPI()
    app.middleware("http")(prometheus_http_middleware)
    route = "/api/drill/{key}"

    @app.get(route)
    async def unavailable(key: str):
        return JSONResponse({"status": "degraded"}, status_code=503)

    counter = HTTP_REQUESTS.labels(method="GET", route=route, status="503")
    baseline = counter._value.get()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (await client.get("/api/drill/sample-id")).status_code == 503
    assert counter._value.get() == baseline + 1
