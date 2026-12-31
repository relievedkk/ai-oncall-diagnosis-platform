"""Cross-node scheduling, identities and authorization. No connections to deployed systems."""

import asyncio
import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.core.fleet_identity import NONCE, RECEIPT, FleetIdentityMiddleware, receipt
from oncall_ops import cluster, fleet, fleet_targets as targets
from oncall_ops.fleet_engine import (
    LAB,
    REMOTE,
    Schedule,
    base_report,
    comparison,
    failure,
    run_phase,
    valid_baseline,
)

ROOT = Path(__file__).resolve().parents[1] / "deploy" / "ha"
PLAN = Schedule(5, 2, 0, 3, 900, 500, 5, 1)


def setup_cluster():
    raw = cluster.read(ROOT / "cluster.example.json")
    raw.update(capacityReadProof=True, publicHost="staging.oncall.example.org")
    raw = json.loads(json.dumps(raw).replace(".invalid", ".internal").replace("0" * 64, "8" * 64))
    cfg = cluster.Cluster.model_validate(raw)
    nodes = cluster.read(ROOT / "nodes.example.json")
    for i, node in enumerate(nodes["items"]):
        node["metadata"]["name"] = f"worker-{i}"
    pods = {"kind": "PodList", "items": []}
    for obj in cluster.render(cfg, "runtime")["items"]:
        if obj["kind"] != "Deployment":
            continue
        template = obj["spec"]["template"]
        role = obj["metadata"]["labels"][cluster.COMPONENT]
        for i in range(2):
            pods["items"].append(
                {
                    "metadata": {
                        **template["metadata"],
                        "namespace": cfg.namespace,
                        "name": f"{role}-{i}",
                        "uid": str(uuid4()),
                    },
                    "spec": {**deepcopy(template["spec"]), "nodeName": f"worker-{i}"},
                    "status": {"conditions": [{"type": "Ready", "status": "True"}]},
                }
            )
    now = datetime.now(UTC)
    manifest = {
        "schema": "oncall.fleet.targets.v1",
        "start": (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end": (now + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "release": cfg.release,
        "anchor": "diag-" + "c" * 16,
        "targets": [
            {"pod": f"api-{i}", "host": f"staging.gateway{i}.example.org"} for i in range(2)
        ],
    }
    return manifest, cfg, nodes, pods


def profile():
    manifest, cfg, nodes, pods = setup_cluster()
    items, window = targets.placements(manifest, cfg, nodes, pods)
    return targets.Profile(items, cfg.release, window, manifest["anchor"], "M" * 40, "T" * 45)


def test_downward_identity_requires_preproduction_and_actual_placement():
    raw, cfg, nodes, pods = setup_cluster()
    for pod in pods["items"]:
        env = {v["name"]: v for v in pod["spec"]["containers"][0]["env"]}
        if pod["metadata"]["name"].startswith("api-"):
            assert (
                env["ONCALL_PROBE_POD_UID"]["valueFrom"]["fieldRef"]["fieldPath"] == "metadata.uid"
            )
            assert env["ONCALL_PROBE_RELEASE"]["value"] == cfg.release
        else:
            assert "ONCALL_PROBE_POD_UID" not in env and "ONCALL_PROBE_RELEASE" not in env
    with pytest.raises(ValidationError):
        cluster.Cluster.model_validate(
            {**cfg.model_dump(), "publicHost": "prod.oncall.example.org"}
        )
    items, window = targets.placements(raw, cfg, nodes, pods)
    window.check(120)
    assert len(items) == len({t.uid for t in items}) == len({t.zone for t in items}) == 2
    assert all("staging" not in repr(t) and t.uid not in repr(t) for t in items)
    cfg.capacityReadProof = False
    with pytest.raises(ValueError):
        targets.placements(raw, cfg, nodes, pods)


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "wrong_release",
        "same_pod",
        "same_uid",
        "not_ready",
        "duplicate_host",
        "same_node",
        "missing_uid",
        "bad_window",
        "long_window",
        "bad_anchor",
        "userinfo",
        "trailing_path",
        "extra",
        "wrong_image",
        "no_proof",
    ],
)
def test_target_scope_rejected(fault):
    raw, cfg, nodes, pods = setup_cluster()
    first, second = sorted(
        (p for p in pods["items"] if p["metadata"]["name"].startswith("api-")),
        key=lambda p: p["metadata"]["name"],
    )
    a, b = raw["targets"]
    if fault == "missing":
        raw["targets"].pop()
    elif fault == "wrong_release":
        raw["release"] = "v0"
    elif fault == "same_pod":
        b["pod"] = a["pod"]
    elif fault == "same_uid":
        second["metadata"]["uid"] = first["metadata"]["uid"]
    elif fault == "not_ready":
        first["status"]["conditions"][0]["status"] = "False"
    elif fault == "duplicate_host":
        b["host"] = a["host"]
    elif fault == "same_node":
        second["spec"]["nodeName"] = first["spec"]["nodeName"]
    elif fault == "missing_uid":
        first["metadata"].pop("uid")
    elif fault == "bad_window":
        raw["start"] = raw["end"]
    elif fault == "long_window":
        raw["end"] = "2099-12-31T00:00:00Z"
    elif fault == "bad_anchor":
        raw["anchor"] += "&limit=100"
    elif fault == "userinfo":
        a["host"] = "staging.user@prod.example.org"
    elif fault == "trailing_path":
        b["host"] += "/new"
    elif fault == "extra":
        raw["token"] = "ignored"
    elif fault == "wrong_image":
        second["spec"]["containers"][0]["image"] = "testing.local/a:latest"
    elif fault == "no_proof":
        first["spec"]["containers"][0]["env"] = []
    with pytest.raises((ValueError, KeyError)):
        targets.placements(raw, cfg, nodes, pods)


def test_preflight_permission_and_no_network_on_failure(tmp_path, monkeypatch, capsys):
    raw, cfg, nodes, pods = setup_cluster()
    args = ["read", "--confirm-release", cfg.release, "--out", str(tmp_path / "report.json")]
    for name, obj in (
        ("cluster", cfg.model_dump()),
        ("nodes", nodes),
        ("pods", pods),
        ("targets", raw),
    ):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(obj), encoding="utf8")
        args.extend(["--" + name, str(path)])
    monkeypatch.setenv("ONCALL_FLEET_MARKER", "a" * 35)
    monkeypatch.setenv("ONCALL_FLEET_TOKEN", "b" * 44)
    allowed = ",".join("https://" + t["host"] for t in raw["targets"])
    monkeypatch.setenv("ONCALL_FLEET_ORIGINS", allowed)
    opts = fleet._parse(args)
    assert fleet._prepare(opts)[0] == REMOTE
    assert fleet.main([*args, "--rate", "6"]) == 2
    assert fleet.main([*args, "--confirm-release", "v0"]) == 2
    monkeypatch.setenv("API_KEY", "b" * 44)
    assert fleet.main(args) == 2
    monkeypatch.delenv("API_KEY")
    monkeypatch.setenv("ONCALL_FLEET_ORIGINS", allowed + ",https://other.example.org")
    assert fleet.main(args) == 2
    capture = capsys.readouterr()
    assert "b" * 44 not in capture.err + capture.out and not (tmp_path / "report.json").exists()


@pytest.mark.parametrize(
    "modified",
    [
        {"rate": 6},
        {"seconds": 41},
        {"workers": 5},
        {"timeout_ms": 5100},
        {"warmup": 16},
        {"withdraw": 3},
        {"minimum": 6},
        {"seconds": 40, "warmup": 1},
        {"rate": True},
        {"p95_ms": 901},
    ],
)
def test_schedule_has_global_bounds(modified):
    PLAN.validate(REMOTE, 2)
    with pytest.raises(ValueError):
        replace(PLAN, **modified).validate(REMOTE, 2)
    with pytest.raises(ValueError):
        PLAN.validate(LAB, 1)
    with pytest.raises(ValueError):
        replace(PLAN, rate=100, seconds=100).validate(LAB, 2)


async def test_identity_is_opt_in_nonce_and_path_specific(monkeypatch):
    p = profile()
    app = FastAPI()

    @app.get("/live")
    @app.post("/live")
    @app.get("/ready")
    async def alive():
        return {"status": "alive"}

    uid = p.targets[0].uid
    nonce = uuid4().hex
    for enabled in (False, True):
        monkeypatch.setenv("ONCALL_PROBE_POD_UID", uid if enabled else "")
        monkeypatch.setenv("ONCALL_PROBE_RELEASE", p.release)
        middleware = FleetIdentityMiddleware(app)
        async with httpx.AsyncClient(
            base_url="http://testserver", transport=httpx.ASGITransport(app=middleware)
        ) as client:
            for url, method, headers in [
                ("/live", "GET", {}),
                ("/live", "GET", {NONCE: "x" * 32}),
                ("/live", "POST", {NONCE: nonce}),
                ("/live", "GET", [(NONCE, nonce), (NONCE, nonce)]),
                ("/ready", "GET", {NONCE: nonce}),
            ]:
                assert RECEIPT not in (await client.request(method, url, headers=headers)).headers
            response = await client.get("/live", headers={NONCE: nonce})
            if enabled:
                assert response.headers[RECEIPT] == receipt(uid, p.release, nonce, "/live")
                assert (
                    uid not in str(response.headers)
                    and "no-store" in response.headers["cache-control"]
                )
            else:
                assert RECEIPT not in response.headers


def request_emulator(p, trace, problem=""):
    def client_for(t, timeout):
        async def answer(req):
            path = req.url.path
            nonce = req.headers[NONCE]
            trace.append((t.slot, path, nonce))
            assert req.method == "GET" and req.url.scheme == "https" and req.url.host == t.host
            assert "Cookie" not in req.headers
            assert req.headers.get("Accept-Encoding") == "identity"
            headers = {
                targets.GATEWAY: p.marker,
                RECEIPT: receipt(t.uid, p.release, nonce, path),
                "Set-Cookie": "session=ignore",
            }
            if path == "/live":
                assert "Authorization" not in req.headers
                if t.slot == "api-02":
                    if problem == "gateway":
                        headers[targets.GATEWAY] = "wrong"
                    if problem == "identity":
                        headers[RECEIPT] = receipt(p.targets[0].uid, p.release, nonce, path)
                    if problem == "replay":
                        headers[RECEIPT] = receipt(t.uid, p.release, trace[0][2], path)
                    if problem == "compression":
                        headers["content-encoding"] = "other"
                    if problem == "redirect":
                        return httpx.Response(302, headers={"location": "https://ignored.invalid"})
                    if problem == "too_big":
                        return httpx.Response(200, headers=headers, content=b" " * 131073)
                return httpx.Response(200, headers=headers, json={"status": "alive"})
            assert req.headers["Authorization"] == "Bearer " + p.token
            assert path in ("/api/aiops/jobs", "/api/aiops/workspace")
            row = {
                "diagnosis_id": p.anchor,
                "service": "checkout",
                "status": "completed",
                "trigger": "alertmanager",
                "alert_name": "HighLatency",
                "alert_status": "resolved",
                "attempt_count": 1,
            }
            if path.endswith("workspace"):
                assert dict(req.url.params) == {"limit": "1", "q": p.anchor}
                if t.slot == "api-02":
                    if problem == "inconsistent":
                        row["service"] = "other-service"
                    elif problem == "new_attempt":
                        row["attempt_count"] = 2
                    elif problem == "wrong_job":
                        row["diagnosis_id"] = "diag-" + "a" * 16
                    elif problem == "retry":
                        row["status"] = "retrying"
                    elif problem == "active":
                        row["alert_status"] = "firing"
                    elif problem == "manual":
                        row["trigger"] = "manual"
                if problem == "access":
                    return httpx.Response(403, headers=headers)
            else:
                assert dict(req.url.params) == {"limit": "1"}
                if problem == "limited":
                    return httpx.Response(429, headers=headers)
                if problem == "timeout":
                    raise httpx.ReadTimeout("private detail")
                if problem == "transport":
                    raise httpx.ConnectError("private detail")
            return httpx.Response(200, headers=headers, json={"jobs": [row], "total": 1})

        return httpx.AsyncClient(
            base_url="https://" + t.host, transport=httpx.MockTransport(answer), timeout=timeout
        )

    return client_for


def remote_report(p):
    result = base_report(REMOTE, PLAN, [{"slot": t.slot, "zone": t.zone} for t in p.targets])
    result["environment"] = p.environment()
    return result


@pytest.mark.parametrize(
    "problem,expected",
    [
        ("gateway", "gateway_mismatch"),
        ("identity", "identity_mismatch"),
        ("replay", "identity_mismatch"),
        ("compression", "unexpected_encoding"),
        ("redirect", "http_302"),
        ("too_big", "read_size"),
        ("access", "http_403"),
        ("wrong_job", "anchor_mismatch"),
        ("inconsistent", "anchor_mismatch"),
        ("retry", "anchor_mismatch"),
        ("active", "anchor_mismatch"),
        ("new_attempt", "anchor_mismatch"),
        ("manual", "anchor_mismatch"),
    ],
)
async def test_preflight_before_credentials_and_consistent_reading(problem, expected):
    trace = []
    p = profile()
    d = remote_report(p)
    with pytest.raises(targets.Halt, match=expected):
        await fleet.measure(d, PLAN, p, request_emulator(p, trace, problem))
    assert not d["passed"] and not d["phases"]
    assert [path for _, path, _ in trace[:2]] == ["/live", "/live"]
    if problem in ("gateway", "identity", "replay", "compression", "redirect", "too_big"):
        assert len(trace) == 2
    assert len({key for _, _, key in trace}) == len(trace)


async def test_expired_window_sends_nothing():
    p = profile()
    trace = []
    p = replace(p, window=targets.Window(p.window.start, datetime.now(UTC) + timedelta(seconds=1)))
    with pytest.raises(targets.Halt, match="outside_window"):
        await fleet.measure(remote_report(p), PLAN, p, request_emulator(p, trace))
    assert not trace
    with pytest.raises(targets.Halt):
        targets.Window(p.window.end, p.window.end + timedelta(minutes=10)).check()
    assert failure(RuntimeError(p.token)) == "runtime_failure"


@pytest.mark.parametrize(
    "problem,expected",
    [("limited", "http_429"), ("timeout", "timeout"), ("transport", "transport_error")],
)
async def test_first_bad_request_stops_and_redacts(problem, expected):
    p = profile()
    trace = []
    report = remote_report(p)
    await fleet.measure(report, PLAN, p, request_emulator(p, trace, problem))
    assert len(report["phases"]) == 1 and not report["passed"]
    assert report["stop_reason"] == "steady:" + expected
    assert len(trace) == 6 and report["phases"][0]["unissued"] == 9
    assert report["phases"][0]["errors"] == 1
    assert not any(
        secret in json.dumps(report)
        for secret in (
            "private detail",
            p.marker,
            p.token,
            p.anchor,
            p.targets[0].host,
            p.targets[0].node,
            p.targets[0].uid,
            "checkout",
        )
    )


async def test_actual_scheduler_balances_one_global_rate_and_detects_bad_baselines():
    p = profile()
    trace = []
    d = remote_report(p)
    await fleet.measure(d, PLAN, p, request_emulator(p, trace))
    d["finished_at"] = datetime.now(UTC).isoformat()
    assert d["passed"] and len(d["phases"]) == 3
    assert [[n["started"] for n in r["nodes"]] for r in d["phases"]] == [[5, 5], [10], [5, 5]]
    assert [r["requests"] for r in d["phases"]] == [20] * 3
    assert all(0 < r["cycle_p95_ms"] <= r["cycle_max_ms"] for r in d["phases"])
    assert all(r["first_drop"] is None for r in d["phases"])
    assert len({n for _, _, n in trace}) == len(trace) == 74
    assert valid_baseline(d, REMOTE, PLAN, d["topology"])
    assert comparison(d, d)["phases"][0]["rps_delta"] == 0
    other = replace(p, anchor="diag-" + "1" * 16)
    assert not comparison(d, remote_report(other))["comparable"]
    for mutate in (
        lambda a: a.pop("finished_at"),
        lambda a: a.update(passed=False),
        lambda a: a["environment"].pop("profile_digest"),
        lambda a: a["phases"].pop(),
        lambda a: a["phases"][1]["nodes"][0].update(slot="api-01"),
        lambda a: a["phases"][0].update(anchor_nodes=1),
        lambda a: a["phases"][0]["nodes"][0].update(completed=4),
        lambda a: a["phases"][0]["routes"]["jobs"].update(requests=7),
        lambda a: a["phases"][0]["audit"].update(anchor_checked=9),
        lambda a: a["phases"][0]["nodes"][0]["routes"]["workspace"].update(p95_ms=600, p99_ms=700),
        lambda a: a["phases"][0]["nodes"][0]["routes"].update(extra={}),
        lambda a: a["phases"][0].update(rps=999),
        lambda a: a["phases"][0].update(cycle_max_ms=-1),
        lambda a: a["phases"][0].update(first_drop={"kind": "scheduler"}),
    ):
        invalid = deepcopy(d)
        mutate(invalid)
        assert not valid_baseline(invalid, REMOTE, PLAN, d["topology"])


async def test_concurrency_backpressure_is_failure_even_for_inflight_cycles():
    plan = replace(PLAN, rate=50, workers=1)

    async def perform(slot, _peer, _index, request):
        await request(slot, "workspace", lambda: asyncio.sleep(0.25))
        await request(slot, "jobs", lambda: asyncio.sleep(0))

    async def audit(started, completed):
        return {"valid": started == completed}

    d = await run_phase("steady", ["a", "b"], 1, plan, perform, audit)
    assert not d["passed"] and d["aborted"] == "backpressure"
    assert d["concurrency_drops"] >= 5 and d["peak_in_flight"] == 1
    assert d["requests"] == 1 and d["unissued"] > 0
    assert d["cycle_p95_ms"] is d["cycle_max_ms"] is None
    snapshot = d["first_drop"]
    assert snapshot["kind"] == "concurrency" and snapshot["in_flight"] == 1
    assert snapshot["requests"][0]["route"] == "workspace"
    assert snapshot["requests"][0]["waiting_ms"] > 0
