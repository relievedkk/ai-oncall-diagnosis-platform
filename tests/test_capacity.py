"""Offline invariants, including denied targets and open-loop backpressure."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from app import capacity_probe as probe
from oncall_ops import capacity

URL = "postgresql+asyncpg://drill:dummy@127.0.0.1:55484/oncall_capacity"
HEADERS = {"write": {"Authorization": "Bearer dummy"}, "read": {"X-API-Key": "dummy"}}
JOB = "diag-0123456789abcdef"


@pytest.mark.parametrize(
    "url",
    [
        "",
        URL + "?host=remote.invalid",
        URL + "?sslmode=prefer",
        URL + "#extra",
        URL + " ",
        URL.replace("127.0.0.1", "localhost"),
        URL.replace("127.0.0.1", "10.0.0.1"),
        URL.replace("55484", "65536"),
        URL.replace("55484", "0"),
        URL.replace("dummy", "dummy@remote.invalid:5432/other"),
        URL.replace("oncall_capacity", "oncall"),
        URL.replace("drill:dummy", "drill"),
    ],
)
def test_reject_targets(url):
    with pytest.raises(ValueError):
        capacity.isolated_url(url, url)


def test_identity_is_explicit():
    assert capacity.isolated_url(URL, URL) == URL
    with pytest.raises(ValueError):
        capacity.isolated_url(URL, URL.replace("55484", "55485"))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"rates": []},
        {"rates": [False]},
        {"rates": [1, 1]},
        {"rates": [3, 2]},
        {"rates": [201]},
        {"rates": [200], "seconds": 200},
        {"seconds": 0},
        {"workers": 65},
        {"warmup": 31},
        {"min_cycles": 0},
        {"timeout_ms": 10001},
        {"p95_ms": 3100},
        {"max_error_pct": float("nan")},
        {"rates": [1, 2, 3, 4], "seconds": 300},
    ],
)
def test_plan_bounds(kwargs):
    with pytest.raises(ValueError):
        capacity.Plan(**({"rates": [1]} | kwargs))


def test_percentiles_include_failures_without_inventing_samples():
    assert capacity.statistics([])["p99_ms"] is None
    data = capacity.statistics(
        [("workspace", x, "ok") for x in range(1, 19)]
        + [("workspace", 19, "http_429"), ("detail", 20, "timeout")]
    )
    assert (data["p50_ms"], data["p95_ms"], data["p99_ms"]) == (10, 19, 20)
    assert data["limited"] == data["timeouts"] == 1
    assert data["errors"] == 2 and data["error_pct"] == 10


@pytest.mark.parametrize("dedicated", [False, True])
async def test_cycle_resolves_same_period_and_checks_contract(dedicated):
    posts = []

    async def handler(request):
        assert request.url.host == "asgi.invalid"
        if request.method == "POST":
            expected = "sources/staging-capacity" if dedicated else "webhook"
            assert request.url.path == "/api/alerts/" + expected
            assert request.headers["Authorization"] == "Bearer dummy"
            item = json.loads(request.content)["alerts"][0]
            posts.append(item)
            return httpx.Response(
                202,
                json={
                    "accepted": True,
                    "received_alerts": 1,
                    "diagnosis_ids": [] if item["status"] == "resolved" else [JOB],
                },
            )
        assert request.headers["X-API-Key"] == "dummy"
        if request.url.path.endswith("workspace"):
            assert request.url.params["q"] == JOB
            return httpx.Response(200, json={"total": 1, "jobs": [{"diagnosis_id": JOB}]})
        assert request.url.path.endswith(JOB)
        return httpx.Response(
            200,
            json={
                "diagnosis_id": JOB,
                "status": "queued",
                "service": "capacity-0",
                "alert_status": "firing",
                "notification_count": 2,
            },
        )

    calls = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://asgi.invalid"
    ) as client:
        assert await probe.cycle(
            client,
            dict(HEADERS, business_source=dedicated),
            "capacity-0",
            0,
            1,
            lambda *args: calls.append(args),
        )
    assert [item[0] for item in calls] == list(capacity.ROUTES)
    assert posts[0] == posts[1]
    assert posts[0]["startsAt"] == posts[-1]["startsAt"]
    assert posts[0]["fingerprint"] == posts[-1]["fingerprint"]
    assert posts[-1]["status"] == "resolved" and "endsAt" in posts[-1]


@pytest.mark.parametrize(
    "mode, expected",
    [
        ("slow", "timeout"),
        ("limit", "http_429"),
        ("broken", "transport_error"),
        ("remote", "http_503"),
        ("invalid", "contract_mismatch"),
    ],
)
async def test_failed_cycle_stops_and_never_echoes_response(mode, expected):
    async def handler(request):
        if mode == "slow":
            await asyncio.sleep(0.2)
        if mode == "broken":
            raise OSError("not_for_output")
        status = {"limit": 429, "remote": 503}.get(mode, 202)
        return httpx.Response(status, json={"not_for_output": "secret"})

    calls = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://asgi.invalid"
    ) as client:
        assert not await probe.cycle(
            client, HEADERS, "capacity-0", 0, 0.01, lambda *args: calls.append(args)
        )
    assert len(calls) == 1 and calls[0][2] == expected
    assert "not_for_output" not in str(calls)


def test_duplicate_must_have_same_id():
    response = httpx.Response(
        202, json={"accepted": True, "received_alerts": 1, "diagnosis_ids": ["other"]}
    )
    with pytest.raises(probe.ProbeError):
        probe.validate_response("duplicate", response, JOB, "service")


async def test_scheduler_stops_instead_of_enqueuing_excess(monkeypatch):
    async def slow(*args):
        await asyncio.sleep(0.3)
        return True

    async def audit(*args):
        return {"valid": True}

    monkeypatch.setattr(probe, "cycle", slow)
    plan = capacity.Plan([100], workers=1)
    stage = await probe.run_stage(None, HEADERS, "service", plan, 100, 1, audit)
    assert not stage["passed"]
    assert stage["peak_in_flight"] <= 1
    assert stage["dropped"] >= 10 and stage["unissued"] > 0
    assert stage["scheduler_drops"] + stage["concurrency_drops"] == stage["dropped"]
    assert stage["max_lag_ms"] >= 0
    assert stage["planned"] == stage["started"] + stage["dropped"] + stage["unissued"]
    assert "safety_stop" in stage["reasons"] and stage["aborted"] == "backpressure"


async def test_auth_failure_aborts_and_audit_errors_fail_closed(monkeypatch):
    async def failure(*args):
        args[-1]("firing", 8, "http_401")
        return False

    async def audit(*args):
        raise RuntimeError("not_for_output")

    monkeypatch.setattr(probe, "cycle", failure)
    plan = capacity.Plan([20])
    stage = await probe.run_stage(None, HEADERS, "service", plan, 20, 3, audit)
    assert stage["aborted"] == "http_401" and stage["completed"] == 0
    assert set(stage["reasons"]) >= {"error_budget", "audit_mismatch", "safety_stop"}
    assert "not_for_output" not in json.dumps(stage)


def test_gate_accounts_for_every_endpoint_not_global_average():
    plan = capacity.Plan([2], seconds=5)
    stage = {
        "planned": 10,
        "started": 10,
        "dropped": 0,
        "completed": 10,
        "audit": {"valid": True},
        "aborted": None,
        "requests": 50,
        "errors": 0,
        "routes": {key: {"p95_ms": 1} for key in capacity.ROUTES},
    }
    assert not capacity.evaluate_stage(stage, plan)
    stage["routes"]["resolved"]["p95_ms"] = 501
    assert capacity.evaluate_stage(stage, plan) == ["route_p95"]
    assert capacity.evaluate_stage(stage, plan, warmup=True) == []
    stage["audit"]["valid"] = False
    assert "audit_mismatch" in capacity.evaluate_stage(stage, plan, warmup=True)
    assert "audit_mismatch" in capacity.evaluate_stage(stage, plan)


def _baseline(plan):
    def phase(n):
        routes = {name: capacity.statistics([(name, 7, "ok")] * n) for name in capacity.ROUTES}
        return {
            **capacity.statistics([("test", 7, "ok")] * (n * 5)),
            "passed": True,
            "rate": 2,
            "planned": n,
            "rps": 10,
            "elapsed_s": n / 2,
            "started": n,
            "completed": n,
            "dropped": 0,
            "unissued": 0,
            "aborted": None,
            "failures": [],
            "reasons": [],
            "routes": routes,
            "audit": {
                "valid": True,
                "jobs": n,
                "resolved": n,
                "notifications": 2 * n,
                "pending": n,
            },
        }

    data = capacity.report_for(plan)
    data.update(
        passed=True,
        cleanup_verified=True,
        highest_passed_rate=2,
        warmup=phase(4),
        stages=[phase(20)],
    )
    return data


@pytest.mark.parametrize(
    "key,value",
    [
        ("rps", 1300),
        ("started", 17),
        ("requests", 2),
        ("audit", {}),
        ("routes", {}),
        ("elapsed_s", float("inf")),
        ("error_pct", None),
    ],
)
def test_inconsistent_baseline_is_rejected(tmp_path, key, value):
    plan = capacity.Plan([2])
    data = _baseline(plan)
    data["stages"][0][key] = value
    path = tmp_path / "report.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        capacity.read_baseline(path, plan)


def test_baseline_requires_matching_plan_and_complete_stages(tmp_path):
    plan = capacity.Plan([2])
    data = _baseline(plan)
    path = tmp_path / "base.json"
    path.write_text(json.dumps(data))
    source = capacity.read_baseline(path, plan)
    data["stages"][0]["p95_ms"] = 9
    assert capacity.compare(data, source)["stages"][0]["p95_ms_delta"] == 2
    data["environment"]["python"] = "different"
    assert not capacity.compare(data, source)["comparable"]
    with pytest.raises(ValueError):
        capacity.read_baseline(path, capacity.Plan([3]))
    data["cleanup_verified"] = False
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        capacity.read_baseline(path, plan)


def test_business_source_has_private_staging_route_for_each_stage(tmp_path):
    from app.services.business_sources import load_sources
    from app.services.catalog_schema import load_catalog

    plan = capacity.Plan([2, 5, 10])
    token = probe.prepare_source(plan, tmp_path)
    routes = load_sources(tmp_path / "sources.json", load_catalog(tmp_path / "catalog.json"))
    route = routes["staging-capacity"]
    assert route.authorize([f"Bearer {token}"])
    assert route.spec.services == [f"capacity-{n}" for n in range(4)]
    assert token not in str(route.public())


def test_business_mode_rejects_legacy_baseline_and_wrong_child(tmp_path, monkeypatch):
    plan = capacity.Plan([2])
    legacy = _baseline(plan)
    base = tmp_path / "base.json"
    base.write_text(json.dumps(legacy))
    with pytest.raises(ValueError):
        capacity.read_baseline(base, plan, capacity.SOURCE_MODE)
    source = dict(legacy, mode=capacity.SOURCE_MODE)
    assert not capacity.compare(source, legacy)["comparable"]
    base.write_text(json.dumps(source))
    assert capacity.read_baseline(base, plan, capacity.SOURCE_MODE)["mode"] == capacity.SOURCE_MODE
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("TEST_DATABASE_URL", URL)
    monkeypatch.setattr(capacity, "_run", lambda *args, **kwargs: legacy)
    target = tmp_path / "business.json"
    args = ["run", "--business-source", "--confirm", capacity.DATABASE, "--out", str(target)]
    assert capacity.main(args) == 1
    assert json.loads(target.read_text("utf8"))["passed"] is False


def test_cli_launch_excludes_provider_keys_and_protects_old_output(tmp_path, monkeypatch):
    def launch(command, **kwargs):
        assert command[2:] == ["-m", "app.capacity_probe", "--confirm", capacity.DATABASE]
        assert "dummy" not in str(command)
        assert "API_KEY" not in kwargs["env"] and "DASHSCOPE_API_KEY" not in kwargs["env"]
        assert kwargs["env"]["DATABASE_URL"] == URL
        plan = capacity.Plan(**json.loads(kwargs["input"]))
        return SimpleNamespace(
            returncode=0, stdout="filtered-log\nCAPACITY:" + json.dumps(_baseline(plan))
        )

    monkeypatch.setenv("DASHSCOPE_API_KEY", "not_for_output")
    monkeypatch.setenv("API_KEY", "not_for_output")
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("TEST_DATABASE_URL", URL)
    monkeypatch.setattr(capacity.subprocess, "run", launch)
    output = tmp_path / "stage.json"
    args = ["run", "--confirm", capacity.DATABASE, "--out", str(output), "--rates", "2"]
    assert capacity.main(args) == 0
    first = output.read_text(encoding="utf8")
    assert "not_for_output" not in first and "filtered-log" not in first and URL not in first
    assert capacity.main(args) == 2
    assert output.read_text(encoding="utf8") == first


def test_cli_fails_closed_when_child_disappears(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("TEST_DATABASE_URL", URL)

    def failed(plan):
        raise RuntimeError("secret")

    monkeypatch.setattr(capacity, "_run", failed)
    target = tmp_path / "report.json"
    assert capacity.main(["run", "--confirm", capacity.DATABASE, "--out", str(target)]) == 1
    data = json.loads(target.read_text(encoding="utf8"))
    assert not data["passed"] and not data["cleanup_verified"] and "secret" not in str(data)
