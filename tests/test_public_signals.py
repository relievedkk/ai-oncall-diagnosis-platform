"""No live network or downloaded datasets are required by this test suite."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from app.evaluation import (
    public_signals as cli,
    signal_metrics as metrics,
    signal_sources as sources,
)
from app.evaluation.signal_replay import deliveries, replay_history

REPORT = Path(__file__).resolve().parents[1] / "static" / "public-signals-v1.json"
ITEM = {
    "id": "test-id-hidden",
    "begin": "2026-02-01T16:00:00+08:00",
    "end": "2026-02-01T09:00:00Z",
    "severity": "high",
    "affected_products": [{"id": "raw-product-id", "title": "external-title"}],
    "external_desc": "untrusted external narrative",
}


def test_dataset_manifest_is_pinned_and_origin_restricted(monkeypatch, tmp_path):
    entries = sources.sources()
    assert len(entries) == 21
    assert sum(name.endswith(".csv") for name in entries) == 17
    assert {
        "NAB-LICENSE.txt",
        "Loghub-LICENSE.txt",
        "BGL_2k.log",
        "combined_windows.json",
    } <= entries.keys()
    for name, (url, digest) in entries.items():
        part = urlsplit(url)
        assert part.scheme == "https" and part.netloc == "raw.githubusercontent.com"
        assert Path(name).name == name and len(digest) == 64
    manifest = json.loads(sources.MANIFEST.read_bytes())
    manifest["checksums"]["../outside.csv"] = "0" * 64
    path = tmp_path / "manifest.json"
    path.write_bytes(sources.packed(manifest))
    monkeypatch.setattr(sources, "MANIFEST", path)
    with pytest.raises(ValueError, match="unexpected dataset"):
        sources.sources()


@pytest.mark.parametrize(
    "response,exception",
    [
        (
            httpx.Response(302, headers={"Location": "https://example.invalid/"}),
            httpx.HTTPStatusError,
        ),
        (httpx.Response(404), httpx.HTTPStatusError),
        (httpx.Response(200, content=b"1234567"), ValueError),
        (httpx.Response(200, headers={"Content-Encoding": "custom"}), ValueError),
    ],
)
def test_rejects_redirects_fatal_status_oversize_and_compression(response, exception):
    calls = []

    def handler(request):
        calls.append(request.url)
        return response

    with httpx.Client(transport=httpx.MockTransport(handler)) as client, pytest.raises(exception):
        sources._download(client, sources.HISTORY_URL, 6)
    assert list(map(str, calls)) == [sources.HISTORY_URL]


def test_retries_only_transient_download_failures(monkeypatch):
    monkeypatch.setattr(sources.time, "sleep", lambda _: None)
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadTimeout("temporary")
        if len(calls) == 2:
            return httpx.Response(503)
        return httpx.Response(200, content=b"ok")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert sources._download(client, sources.HISTORY_URL, 2) == b"ok"
    assert len(calls) == 3


def test_changed_download_or_cache_is_not_silently_replaced(tmp_path, monkeypatch):
    entry = {"one.csv": ("https://example.invalid/one.csv", sources.sha(b"correct"))}
    monkeypatch.setattr(sources, "sources", lambda: entry)
    monkeypatch.setattr(sources, "_download", lambda *args: b"different")
    with pytest.raises(ValueError, match="checksum"):
        sources.fetch(tmp_path, frozen=True)
    file = tmp_path / "one.csv"
    assert not file.exists()
    file.write_bytes(b"old")
    monkeypatch.setattr(sources, "_download", lambda *args: pytest.fail("unexpected download"))
    with pytest.raises(ValueError, match="checksum"):
        sources.fetch(tmp_path)
    with pytest.raises(ValueError, match="checksum"):
        sources.load_inputs(tmp_path, frozen=True)
    assert file.read_bytes() == b"old"


def test_frozen_replay_does_not_require_a_live_provider(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "sources", lambda: {})
    monkeypatch.setattr(sources, "_download", lambda *args: pytest.fail("unexpected network"))
    assert cli.main(["fetch", "--cache", str(tmp_path), "--frozen-history"]) == 0
    data, history = sources.load_inputs(tmp_path, frozen=True)
    assert not data and len(history["incidents"]) == 8
    target = tmp_path / "history.json"
    monkeypatch.setattr(sources, "FROZEN", target)
    target.write_bytes(json.dumps(history, indent=2).replace("\n", "\r\n").encode())
    assert sources.frozen_history() == history
    history["incidents"].pop()
    target.write_bytes(sources.packed(history))
    with pytest.raises(ValueError, match="checksum"):
        sources.frozen_history()


def test_failed_refresh_keeps_last_valid_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "incidents.json"
    previous = sources.packed([ITEM])
    path.write_bytes(previous)
    monkeypatch.setattr(sources, "sources", lambda: {})
    monkeypatch.setattr(sources, "_download", lambda *args: b"[]")
    with pytest.raises(ValueError):
        sources.fetch(tmp_path, refresh_history=True)
    assert path.read_bytes() == previous and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [ITEM, ITEM],
        [None],
        [{**ITEM, "severity": "unknown"}],
        [{**ITEM, "id": ""}],
        [{**ITEM, "begin": "not a time"}],
        [{**ITEM, "end": "2026-02-01T07:00:00Z"}],
        [{**ITEM, "end": False}, {**ITEM, "id": "other"}],
        [{**ITEM, "affected_products": []}],
        [{**ITEM, "affected_products": [None]}],
        [{**ITEM, "affected_products": [{"id": "p"}, {"id": "p"}]}],
    ],
)
def test_malformed_history_is_rejected(rows):
    with pytest.raises(ValueError):
        sources.project_history(sources.packed(rows))


def test_incident_projection_excludes_unresolved_and_never_records_raw_text():
    other = {**ITEM, "id": "active", "end": None}
    raw = sources.packed([ITEM, other])
    data = sources.project_history(raw)
    assert data["source_sha256"] == sources.sha(raw) and data["active_excluded"] == 1
    assert len(data["incidents"]) == 1
    incident = data["incidents"][0]
    assert incident["begin"] == "2026-02-01T08:00:00+00:00"
    for text in [
        "test-id-hidden",
        "raw-product-id",
        "external-title",
        "untrusted external narrative",
    ]:
        assert text not in str(incident)
    assert set(incident) == {"id", "begin", "end", "severity", "products"}
    batch = next(deliveries(incident, "firing"))
    assert batch.alerts[0].labels["environment"] == "public-replay"


async def test_same_service_recurrent_days_and_webhook_batch_boundaries():
    products = [{"id": f"item-{i}"} for i in range(101)]
    sample = {**ITEM, "affected_products": products}
    another = {
        **sample,
        "id": "another",
        "begin": "2026-02-01T09:30:00Z",
        "end": "2026-02-01T09:40:00Z",
        "severity": "low",
    }
    history = sources.project_history(sources.packed([another, sample]))
    assert [len(b.alerts) for b in deliveries(history["incidents"][0], "firing")] == [100, 1]
    result = await replay_history(history)
    assert result["passed"] and result["cycles"] == 202 and result["distinct_products"] == 101
    assert result["correct_queue"] == result["isolated_periods"] == result["late_reuses"] == 202


async def test_shipped_replay_matches_public_history_and_report_digest():
    report = json.loads(REPORT.read_bytes())
    digest = report.pop("digest")
    assert sources.sha(sources.packed(report)) == digest
    assert report["production_eligible"] is False and report["scope"] == "public"
    snapshot = sources.frozen_history()
    assert report["source"]["projection_sha256"] == sources.sha(sources.packed(snapshot))
    assert report["source"]["incident_sha256"] == snapshot["source_sha256"]
    assert report["source"]["manifest_sha256"] == sources.sha(
        sources.packed(json.loads(sources.MANIFEST.read_bytes()))
    )
    assert report["passed"] is True
    assert report["events"] == await replay_history(snapshot)
    assert report["metrics"]["rows"] == 67740
    assert report["logs"]["rows"] == 2000


def test_label_is_held_out_from_log_filter_and_severity_is_not_an_incident():
    def log(label, level):
        return f"{label} time date host stamp host subsystem component {level} code 12345678"

    raw = "\n".join([log("-", "FATAL"), log("TAG", "FATAL"), log("TAG", "INFO")]).encode()
    result = metrics.log_report(raw)
    assert result["passed"] and result["rows"] == 3
    assert result["matched_alerts"] == result["missed_alerts"] == result["non_alert_matches"] == 1
    assert result["largest_pattern"] == 2 and "12345678" not in str(result)
    with pytest.raises(ValueError):
        metrics.log_report(b"bad format")


def test_comparison_resets_after_gaps_and_keeps_sparse_spikes_visible():
    rows = [(i * 300, 1.0) for i in range(26)] + [(26 * 300, 2.0)]
    assert metrics._trend_checks(rows) == [(26 * 300, True, False)]
    assert metrics._trend_checks(rows[:-1] + [(27 * 300, 2.0)]) == []
    rows[8] = (8 * 300, None)
    assert metrics._trend_checks(rows) == []
    assert metrics._cpu_windows({i * 300: float(i) for i in range(60) if i != 35})[1:] == (1, 59)


def test_metric_report_counts_conflicts_and_gaps_without_scoring_them():
    def stamp(i):
        return (datetime(2026, 1, 1) + timedelta(minutes=i * 5)).isoformat(sep=" ")

    name = "net_bytes.csv"
    rows = ["timestamp,value"]
    # The first 27 observations are regular. A duplicate then breaks the
    # comparison window, and a gap prevents it from refilling in this sample.
    for i in range(56):
        if i == 41:
            continue
        rows.append(f"{stamp(i)},{100 if i == 26 else 10}")
        if i in (27, 29):
            rows.append(f"{stamp(i)},{20 if i == 27 else 10}")
    labels = {f"realAWSCloudwatch/{name}": [[stamp(26), stamp(26)], [stamp(27), stamp(29)]]}
    report = metrics.metric_report(
        {name: "\n".join(rows).encode(), "combined_windows.json": json.dumps(labels).encode()}
    )
    assert report["rows"] == 57 and report["duplicate_rows"] == 2
    assert report["irregular_intervals"] == report["conflicting_instants"] == 1
    assert report["windows"] == 2 and report["eligible_windows"] == 1
    assert report["eligible_points"] == report["single_hits"] == 1
    assert report["median_hits"] == report["outside_points"] == 0
    assert not report["passed"]  # A partial download cannot pass the full dataset check.


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("when,value\n", "schema"),
        ("timestamp,value\n", "empty"),
        ("timestamp,value\n2026-01-01,NaN", "nonfinite"),
        ("timestamp,value\n2026-01-02,2\n2026-01-01,1", "unsorted"),
        ("timestamp,value\n2026-01-01,1\n2026-01-01,1", "duplicate CPU"),
    ],
)
def test_refuse_invalid_real_metric_input(content, message):
    name = "sample_cpu_utilization_data.csv"
    labels = json.dumps({f"realAWSCloudwatch/{name}": []}).encode()
    with pytest.raises(ValueError, match=message):
        metrics.metric_report({name: content.encode(), "combined_windows.json": labels})


def test_cli_verifies_without_writing_and_protects_unrelated_targets(tmp_path, monkeypatch):
    reference = REPORT.read_bytes()

    async def evaluate(cache, *, frozen):
        assert cache == tmp_path and frozen
        return json.loads(reference)

    monkeypatch.setattr(cli, "evaluate", evaluate)
    cmd = ["run", "--cache", str(tmp_path), "--frozen-history"]
    target = tmp_path / "result.json"
    assert cli.main(cmd + ["--report", str(target)]) == 0
    assert cli.main(cmd + ["--verify", str(target)]) == 0
    target.write_bytes(b"{}")
    assert cli.main(cmd + ["--verify", str(target)]) == 1
    assert cli.main(cmd + ["--report", str(target)]) == 2
    assert target.read_bytes() == b"{}"
    assert cli.main(cmd + ["--report", str(tmp_path / "unexpected.txt")]) == 2


def test_offline_run_never_fetches_missing_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "_download", lambda *args: pytest.fail("unexpected network"))
    assert cli.main(["run", "--cache", str(tmp_path)]) == 2
    assert not list(tmp_path.iterdir())
