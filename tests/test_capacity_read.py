"""Gateway checks never leave the process. All HTTP is served by MockTransport."""

import json
from types import SimpleNamespace

import httpx
import pytest

from app import capacity_probe as probe
from oncall_ops import capacity

HOST = "staging.oncall.example"
MARKER = "a" * 48
TOKEN = "b" * 48
GATEWAY = {"X-Oncall-Capacity-Read": MARKER}


@pytest.fixture
def gateway(monkeypatch):
    settings = {
        "ONCALL_CAPACITY_READ_ORIGIN": "https://" + HOST,
        "ONCALL_CAPACITY_READ_TOKEN": TOKEN,
        "ONCALL_CAPACITY_READ_MARKER": MARKER,
    }
    for key, val in settings.items():
        monkeypatch.setenv(key, val)
    return settings


@pytest.mark.parametrize(
    "host",
    [
        "monitor.example",
        "prod.oncall.example",
        "127.0.0.1",
        "staging.example",
        "staging.test.internal:8080",
        "staging.test.example?other",
        "preprod.test.example/app",
        "staging.example.com@other.example",
        "staging.example.com.",
        "staging.127.0.0.1",
    ],
)
def test_read_target_rejected(monkeypatch, gateway, host):
    monkeypatch.setenv("ONCALL_CAPACITY_READ_ORIGIN", "https://" + host)
    with pytest.raises(ValueError):
        capacity.read_settings(capacity.Plan([2], workers=2), host)


@pytest.mark.parametrize(
    "field,new_value",
    [
        ("ONCALL_CAPACITY_READ_ORIGIN", "http://" + HOST),
        ("ONCALL_CAPACITY_READ_ORIGIN", "https://preprod.other.example"),
        ("ONCALL_CAPACITY_READ_MARKER", ""),
        ("ONCALL_CAPACITY_READ_TOKEN", MARKER),
        ("ONCALL_CAPACITY_READ_TOKEN", "short"),
        ("API_KEY", TOKEN),
        ("DASHSCOPE_API_KEY", TOKEN),
        ("ALERTMANAGER_WEBHOOK_TOKEN", TOKEN),
    ],
)
def test_read_origin_and_token_separation(monkeypatch, gateway, field, new_value):
    monkeypatch.setenv(field, new_value)
    with pytest.raises(ValueError):
        capacity.read_settings(capacity.Plan([2], workers=2), HOST)


@pytest.mark.parametrize(
    "kwargs", [{"rates": [1, 6]}, {"workers": 5}, {"timeout_ms": 5001}, {"seconds": 119}]
)
def test_preproduction_limits_are_stricter(gateway, kwargs):
    plan = capacity.Plan(**({"rates": [1], "workers": 2} | kwargs))
    with pytest.raises(ValueError):
        capacity.read_settings(plan, HOST)


async def test_credential_free_preflight_blocks_wrong_gateway(gateway):
    seen = []

    async def handler(request):
        seen.append(request.url.path)
        assert "Authorization" not in request.headers
        return httpx.Response(200, json={"status": "ok"})

    plan = capacity.Plan([1], seconds=1, workers=1)
    report = capacity.report_for(plan, capacity.READ_MODE)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://" + HOST
    ) as client:
        with pytest.raises(probe.ProbeError, match="gateway_mismatch"):
            await probe.stages(client, gateway, plan, report, None, read_only=True)
    assert seen == ["/live"]
    assert report["stages"] == []


@pytest.mark.parametrize(
    "mode,reason",
    [
        ("redirect", "http_302"),
        ("busy", "http_429"),
        ("slow", "timeout"),
        ("unmarked", "read_gateway_mismatch"),
        ("large", "read_response_too_large"),
        ("invalid", "contract_mismatch"),
        ("encoding", "unexpected_encoding"),
    ],
)
async def test_read_refuses_unapproved_content_and_aborts(gateway, mode, reason):
    calls = []

    async def handler(request):
        calls.append(request.url.path)
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        if mode == "slow":
            raise httpx.ReadTimeout("not_for_output")
        if mode == "redirect":
            return httpx.Response(302, headers={"location": "https://other.invalid"})
        if mode == "busy":
            return httpx.Response(429)
        if mode == "large":
            return httpx.Response(200, headers=GATEWAY, content=b"x" * 131073)
        if mode == "encoding":
            return httpx.Response(200, headers={**GATEWAY, "content-encoding": "other"})
        return httpx.Response(
            200, headers={} if mode == "unmarked" else GATEWAY, json={"secret": "not_for_output"}
        )

    async def audit(*args):
        return {"valid": False, "read_only": True}

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://" + HOST
    ) as client:
        stage = await probe.run_stage(
            client, gateway, "service", capacity.Plan([5], workers=2), 5, 1, audit, read_only=True
        )
    assert calls == ["/api/aiops/workspace"]
    assert stage["aborted"] == reason
    assert not stage["passed"]
    assert "not_for_output" not in json.dumps(stage) and TOKEN not in json.dumps(stage)


async def test_read_uses_only_allowlisted_gets_and_never_replays_cookies(gateway):
    calls = []

    async def handler(request):
        calls.append(request.url.path)
        assert request.url.host == HOST and request.method == "GET"
        assert "cookie" not in request.headers
        if request.url.path == "/live":
            assert "Authorization" not in request.headers
        else:
            assert request.url.params["limit"] == "1"
            assert request.headers["Authorization"] == "Bearer " + TOKEN
        return httpx.Response(
            200,
            headers={**GATEWAY, "set-cookie": "session=no-replay"},
            json={"total": 1, "jobs": [{"service": "not_for_output"}]},
        )

    async def audit(*args):
        return {"valid": True, "read_only": True}

    plan = capacity.Plan([1], seconds=1, workers=1, warmup=0, min_cycles=1)
    report = capacity.report_for(plan, capacity.READ_MODE)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://" + HOST
    ) as client:
        await probe.stages(client, gateway, plan, report, audit, read_only=True)
    assert calls == ["/live", "/api/aiops/workspace", "/api/aiops/jobs"]
    assert report["stages"][0]["passed"]
    assert "not_for_output" not in json.dumps(report)


def test_read_child_has_no_database_credentials(gateway, monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "deployment-secret")

    def launch(command, **kwargs):
        assert command[-2:] == ["--confirm-read", HOST]
        assert "DATABASE_URL" not in kwargs["env"]
        assert TOKEN not in str(command)
        plan = capacity.Plan(**json.loads(kwargs["input"]))
        assert plan.rates == [1, 2] and plan.workers == 2
        data = capacity.report_for(plan, capacity.READ_MODE)
        return SimpleNamespace(returncode=0, stdout="CAPACITY:" + json.dumps(data))

    monkeypatch.setattr(capacity.subprocess, "run", launch)
    file = tmp_path / "out.json"
    assert capacity.main(["read", "--confirm-host", HOST, "--out", str(file)]) == 1
    parsed = file.read_text(encoding="utf8")
    assert "preproduction_readonly" in parsed and MARKER not in parsed and TOKEN not in parsed
