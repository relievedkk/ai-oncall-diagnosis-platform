"""Sender configuration offline and under explicit origin and service restrictions."""

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from app.services.business_sources import load_sources
from app.services.catalog_schema import load_catalog
from oncall_ops import onboarding

ROOT = Path(__file__).resolve().parents[1] / "config"
CATALOG = ROOT / "service_catalog.example.json"
SOURCES = ROOT / "business_sources.example.json"
ALERT = ROOT / "business_alert.example.json"
HOST = "https://staging.oncall.example"
TOKEN = "/run/secrets/commerce"
SOURCE = "staging-commerce"


def _route():
    return load_sources(SOURCES, load_catalog(CATALOG), check_tokens=False)[SOURCE]


def _args(path, sample=ALERT):
    return [
        "--catalog",
        str(CATALOG),
        "--sources",
        str(SOURCES),
        "--sample",
        str(sample),
        "--source",
        SOURCE,
        "--origin",
        HOST,
        "--sender-token-file",
        TOKEN,
        "--out",
        str(path),
    ]


def test_source_authorization_and_route_contract(tmp_path, capsys):
    path = tmp_path / "output.yml"
    assert onboarding.main(_args(path)) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["rules"] == 2 and result["sample_checked"] and result["mode"] == "shadow"
    assert not result["deployed"] and not result["credentials_checked"]
    output = path.read_text(encoding="utf8")
    assert "oncall-commerce-staging" not in output
    data = json.loads(output)
    route = data["route"]
    assert route["receiver"] == "unmatched" and route["group_by"] == ["..."]
    assert data["receivers"][0] == {"name": "unmatched"}
    assert {tuple(r["matchers"]) for r in route["routes"]} == {
        (
            'environment="staging"',
            'oncall_route="diagnosis"',
            f'service="{name}"',
            f'alertname="{rule}"',
        )
        for name, rule in (("checkout", "CheckoutHighP95"), ("orders", "OrdersUnavailable"))
    }
    dest = data["receivers"][1]["webhook_configs"][0]
    assert dest["send_resolved"] and dest["url"] == HOST + "/api/alerts/sources/" + SOURCE
    assert dest["http_config"] == {
        "follow_redirects": False,
        "authorization": {"credentials_file": TOKEN, "type": "Bearer"},
    }
    assert onboarding.main(_args(path)) == 2 and path.read_text(encoding="utf8") == output


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:1234",
        "http://127.0.0.1:9000",
        "https://a.b/@host",
        "https://admin@a.b",
        "https://xyz..com",
        "https://a.b/?x=y",
        "https://a.b#test",
        "https://example.org:65536",
        "https://example.com/",
        "https://127.0.0.1",
        "https://[::1]",
        "https://a.b\n",
    ],
)
def test_no_origin_confusion(origin):
    with pytest.raises(ValueError):
        onboarding.sender(_route(), origin, TOKEN)
    assert onboarding.endpoint("http://127.0.0.1:4567", local=True, environment="staging")
    with pytest.raises(ValueError):
        onboarding.endpoint("http://127.0.0.1:4567", local=True, environment="production")


@pytest.mark.parametrize(
    "file",
    [
        "",
        "relative",
        "/dir/../file",
        "//host/file",
        "/",
        "c:\\secrets",
        "/$token",
        "/file\x00",
        "/tmp/x\n",
    ],
)
def test_absolute_mounted_file_required(file):
    with pytest.raises(ValueError):
        onboarding.sender(_route(), HOST, file)


@pytest.mark.parametrize(
    "bad",
    ["misroute", "wrong_service", "environment", "missing_route", "truncated", "duplicate_key"],
)
def test_sample_fails_closed_without_echoing_raw_messages(tmp_path, capsys, bad):
    payload = json.loads(ALERT.read_text(encoding="utf8"))
    raw = payload["alerts"][0]
    labels = raw["labels"]
    raw["annotations"] = {"description": "never-echo-this-payload"}
    match bad:
        case "misroute":
            labels["alertname"] = "UnlistedAlert"
        case "wrong_service":
            labels["job"] = "orders"
        case "environment":
            labels.pop("environment")
        case "missing_route":
            labels.pop("oncall_route")
        case "truncated":
            payload["truncatedAlerts"] = 1
    p = tmp_path / "sample.json"
    value = json.dumps(payload)
    if bad == "duplicate_key":
        value = '{"status":"resolved",' + value[1:]
    p.write_text(value, encoding="utf8")
    out = tmp_path / "generated.yml"
    assert onboarding.main(_args(out, p)) in (1, 2)
    assert not out.exists()
    output = capsys.readouterr()
    assert "never-echo" not in output.out + output.err


def test_impossible_routes_not_generated():
    r = deepcopy(_route())
    r.services[0]["rules"].append(r.services[0]["rules"][0])
    with pytest.raises(ValueError):
        onboarding.sender(r, HOST, TOKEN)
    for mode in ("drain", "disabled"):
        r = _route()
        with pytest.raises(ValueError):
            onboarding.sender(
                replace(r, spec=r.spec.model_copy(update={"mode": mode})), HOST, TOKEN
            )
