import json

import pytest

from app.services import public_data_monitor as monitor


def _source(kind="google_status"):
    return monitor.PublicSource(
        id="test-public-source",
        kind=kind,
        url="https://status.cloud.google.com/incidents.json" if kind == "google_status" else "https://www.githubstatus.com/api/v2/incidents.json",
        license="test public feed",
    )


def test_google_status_is_normalized_without_narrative_trust():
    source = _source()
    rows = monitor._normalize_google(
        source,
        [{"id": "incident-1", "begin": "2026-01-01T00:00:00Z", "end": None, "summary": "service degraded", "affected_products": [{"id": "compute", "title": "Compute"}]}],
        "a" * 64,
        monitor.datetime.now(monitor.UTC),
    )
    assert len(rows) == 1
    assert rows[0].status == "active"
    assert rows[0].signals == ["public_status_incident"]
    assert rows[0].source_sha256 == "a" * 64


def test_statuspage_is_normalized():
    rows = monitor._normalize_statuspage(
        _source("statuspage"),
        {"incidents": [{"id": "i-1", "name": "API outage", "status": "resolved", "impact": "major", "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:05:00Z"}]},
        "b" * 64,
        monitor.datetime.now(monitor.UTC),
    )
    assert rows[0].status == "resolved"
    assert rows[0].severity == "major"


def test_registry_rejects_unallowlisted_host(tmp_path, monkeypatch):
    path = tmp_path / "public_sources.json"
    path.write_text(json.dumps({"schema": "oncall.public.source-registry.v1", "sources": [{"id": "bad-source", "kind": "google_status", "url": "https://example.com/feed.json", "license": "test"}]}), encoding="utf-8")
    monkeypatch.setattr(monitor.config, "public_sources_path", str(path))
    with pytest.raises(ValueError, match="allowlisted"):
        monitor._load_registry()
