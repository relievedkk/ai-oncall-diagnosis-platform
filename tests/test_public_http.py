"""A surge in HTTP 4xx must remain visible even with a full 5xx budget."""

import json

import pytest

from app.core.evidence import PROVENANCE_LABELS
from app.core.http_sli import availability_query, parse_availability
from app.core.metric_series import summarize_matrix
from app.evaluation import public_http as public
from app.services.catalog_schema import Availability

POLICY = Availability(counter="http_total")


def row(code="200", count=100, ts=0, **labels):
    return {"metric": {"status": code, **labels}, "value": [ts, count]}


def vector(*rows):
    return {"status": "success", "data": {"resultType": "vector", "result": list(rows)}}


def test_http_444_and_499_are_visible_without_reclassifying_client_errors():
    payload = vector(
        row("200", 1800.5), row("444", 100), row("499", 50), row("404", 48.5), row("503", 1)
    )
    result = parse_availability(payload, POLICY)
    assert result["state"] == "ok" and result["total"] == 2000 and result["bad"] == 1
    assert result["remaining"] == 1 and result["actual"] == 99.95
    assert result["by_class"] == {"1xx": 0, "2xx": 1800.5, "3xx": 0, "4xx": 198.5, "5xx": 1}
    assert result["special_statuses"] == {"444": 100, "499": 50}


@pytest.mark.parametrize(
    "payload",
    [
        vector(row(count=True)),
        vector(row(ts=True)),
        vector(row(ts=float("nan"))),
        vector(row(ts=-1)),
        vector(row(ts=2), row("429", ts=3)),
        vector(row(), row(count=101)),
        vector(row("200.0")),
        vector(row("299", source=None)),
        vector({"metric": {"status": "200"}, "value": "123"}),
        vector({"metric": {"status": "200"}, "value": [0, 1, 2]}),
        vector({"value": [0, 1]}),
        vector(*[row() for _ in range(601)]),
        {**vector(row()), "warnings": ["truncated"]},
        {"status": "success", "data": {"resultType": "vector", "result": None}},
    ],
)
def test_unreliable_http_counters_fail_closed(payload):
    with pytest.raises(ValueError):
        parse_availability(payload, POLICY)


@pytest.mark.parametrize(
    "labels",
    [
        {"environment": "public-replay"},
        {"is_demo": "TRUE"},
        {"demo": "1"},
        {"scope": "public"},
        {"source": "synthetic"},
        {"provenance": "demo"},
        {"data_source": "sample"},
        {"production_eligible": "false"},
    ],
)
def test_source_labels_survive_counter_grouping_and_prevent_budget_use(labels):
    expr = availability_query("orders", POLICY, 7)
    assert all(k in expr for k in PROVENANCE_LABELS)
    demo = row("200", 1200, **labels)
    result = parse_availability(vector(demo), POLICY)
    assert result["state"] == "demo" and result["is_demo"]
    assert result["actual"] == 100 and result["remaining"] is None and result["burn"] is None
    mixed = parse_availability(vector(demo, row("503", 12)), POLICY)
    assert mixed == {"state": "unavailable", "reason": "mixed_sources", "is_demo": True}


def test_independent_production_origins_can_share_one_status():
    result = parse_availability(
        vector(row("200", 10, environment="prod-east"), row("200", 990, environment="prod-west")),
        POLICY,
    )
    assert result["state"] == "ok" and result["total"] == 1000


def test_demo_and_business_metric_series_do_not_share_one_chart():
    matrix = {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [
                {"metric": {"environment": env}, "values": [[0, "1"]]}
                for env in ("prod", "public-replay")
            ],
        },
    }
    assert summarize_matrix("request_rate", matrix, 0, 1, 0) == {
        "status": "partial",
        "reason": "mixed_sources",
        "is_demo": True,
    }


@pytest.mark.parametrize(
    "job,days", [("", 1), ("bad quote", 1), ("orders", True), ("orders", 0), ("orders", 91)]
)
def test_http_query_is_catalog_bound(job, days):
    with pytest.raises(ValueError):
        availability_query(job, POLICY, days)


def test_ambiguous_status_label_cannot_hide_provenance():
    with pytest.raises(ValueError):
        availability_query("orders", Availability(counter="api_total", status_label="scope"), 1)


def test_public_traffic_source_is_reproducible_without_raw_files_or_network(tmp_path, monkeypatch):
    monkeypatch.setattr(public.httpx, "Client", lambda **_: pytest.fail("network attempted"))
    path = tmp_path / "replay.json"
    assert public.main([]) == 0
    assert public.main(["--report", str(path)]) == 0
    assert public.main(["--verify", str(path)]) == 0
    report = json.loads(path.read_bytes())
    assert report["day"] == {
        "total": 178939,
        "classes": {"1xx": 0, "2xx": 121694, "3xx": 7088, "4xx": 50157, "5xx": 0},
        "closed_444": 47588,
        "closed_499": 368,
    }
    assert report["peak_minute"] == 589 and report["minimum_minute"] == 8
    assert len(report["hours"]) == 24 and report["minute_count"] == 1440
    assert not report["production_eligible"] and report["scope"] == "public"
    assert (
        report["source"]["license"] == "CC BY 4.0"
        and report["source"]["author"] == "Grzegorz Chodak"
    )
    assert "LogJson" not in path.read_text() and "GET /" not in path.read_text()
    path.write_bytes(b'{"unrelated":true}')
    assert public.main(["--report", str(path)]) == 2 and path.read_bytes() == b'{"unrelated":true}'
    assert public.main(["--verify", str(path)]) == 1


def test_no_drift_or_reshuffling_of_frozen_counts(tmp_path, monkeypatch):
    rows = public.load_minutes()
    rows[0], rows[-1] = rows[-1], rows[0]
    with pytest.raises(ValueError):
        public.report(rows)
    with pytest.raises(ValueError):
        public.report(rows[:-1])
    with pytest.raises(ValueError):
        public.projection(b"incomplete")
    path = tmp_path / "tampered.json"
    path.write_bytes(b'{"minutes":[]}')
    monkeypatch.setattr(public, "MINUTES", path)
    assert public.main([]) == 2


def test_remote_verification_honors_exact_url_and_rejects_a_wrong_file(monkeypatch):
    received = []

    def fetch(client, url, maximum):
        assert not client.follow_redirects and not client.trust_env
        assert url == public.SOURCE_URL and maximum == public.SOURCE_BYTES
        received.append(url)
        return b"invalid body"

    monkeypatch.setattr(public, "_download", fetch)
    assert public.main(["--check-source"]) == 2 and received == [public.SOURCE_URL]


def test_projection_boundaries_and_no_request_data_retained():
    def sample(time, status=200):
        return f'private - - [{time} +0100] "GET /private HTTP/1.1" {status} 22 "private" "private"\n'.encode()

    first = sample("07/Dec/2025:00:00:03")
    end = sample("08/Dec/2025:00:00:02", 444)
    rows = public.project_rows(
        [first, sample("07/Dec/2025:00:01:02"), sample("07/Dec/2025:00:01:03"), end]
    )
    assert len(rows) == 1440 and "private" not in str(rows)
    assert rows[0][0] == 2 and rows[1][0] == 1 and rows[-1][public.CODES.index("444")] == 1
    for bad in (
        [end, first],
        [sample("07/Dec/2025:00:00:02")],
        [sample("08/Dec/2025:00:00:03")],
        [sample("07/Dec/2025:00:00:05", 503)],
        [b"broken row"],
    ):
        with pytest.raises(ValueError):
            public.project_rows(bad)
