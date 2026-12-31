"""Round-trip public monitoring and e-commerce traffic through Prometheus' real storage and PromQL."""

import asyncio
import csv
import io
import os
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from public_signal_containers import local_container, local_docker

from app.config import config
from app.core.evidence import successful_observation
from app.evaluation.public_http import CODES, FIRST, LAST, POLICY, load_minutes, report
from app.evaluation.signal_metrics import STEP, _time
from app.evaluation.signal_sources import load_inputs
from app.services import observability, reliability
from mcp_servers import monitor_server as monitor

# Same pinned, unmodified upstream base as monitoring/Dockerfile.
IMAGE = "prom/prometheus@sha256:5ce7540c3c00ef4ab0c9d2c995c6a5b9c421f44b4a115d97a2c7af3b1c21cbb0"
_START = """
trap 'exit 0' TERM INT
while ! test -e /prometheus/import-ok; do sleep 1; done
printf 'scrape_configs: []\\n' > /prometheus/test.yml
exec /bin/prometheus --config.file=/prometheus/test.yml --storage.tsdb.path=/prometheus/tsdb \
 --storage.tsdb.retention.time=180d --web.listen-address=0.0.0.0:9090
"""
_IMPORT = """
tr -d '\\r' > /prometheus/input.om
/bin/promtool tsdb create-blocks-from openmetrics --quiet /prometheus/input.om /prometheus/tsdb
touch /prometheus/import-ok
"""


def _openmetrics(cache):
    records, _ = load_inputs(cache, frozen=True)
    series = {}
    lines = ["# TYPE oncall_process_cpu_percent gauge"]
    for name, raw in sorted(records.items()):
        if "_cpu_utilization_" not in name:
            continue
        label = f"nab-{len(series) + 1}"
        series[label] = {}
        for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
            when, value = _time(row["timestamp"]), float(row["value"])
            assert when not in series[label]
            series[label][when] = value
            lines.append(
                f'oncall_process_cpu_percent{{job="{label}",environment="public-replay"}} {value!r} {when}'
            )
    lines.append("# EOF")
    assert len(series) == 10 and sum(map(len, series.values())) == 40320
    return series, "\n".join(lines) + "\n"


async def _ready(client):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            if (await client.get("/-/ready", timeout=2)).is_success:
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.25)
    pytest.fail("Disposable Prometheus failed to start")


async def _roundtrip(client, label, expression, samples):
    begin, last = min(samples), max(samples)
    span = STEP * observability.INTERVALS
    gaps = [ts for ts in range(begin, last + 1, STEP) if ts not in samples]
    starts = set(range(begin, last - span + 1, span + STEP))
    starts.add(last - span)
    starts.update(ts - span for ts in gaps)
    checked = set()

    async def window(start):
        result = await observability._query(client, "cpu", expression, start, STEP, 6)
        times = range(start, start + span + 1, STEP)
        expected = [samples.get(ts) for ts in times]
        status = "available" if expected[-1] is not None else "stale"
        assert result["status"] == status
        assert result["points"] == expected and result["is_demo"] is True
        checked.update(t for t in times if t in samples)

    windows = sorted(starts)
    for offset in range(0, len(windows), 4):
        await asyncio.gather(*(window(t) for t in windows[offset : offset + 4]))
    assert checked == set(samples)

    # Larger tool windows and explicit ends at every missing sample. Preserve
    # the source's original time axis and evidence provenance through PromQL.
    tool_starts = list(range(begin, last, STEP * 1000))
    ranges = [(ts, min(ts + STEP * 999, last)) for ts in tool_starts]
    ranges += [(ts - span, ts) for ts in gaps]
    observed = set()
    for start, end in ranges:
        result = await asyncio.to_thread(
            monitor._query_service_metric,
            label,
            "cpu",
            datetime.fromtimestamp(start, UTC).isoformat(),
            datetime.fromtimestamp(end, UTC).isoformat(),
            "5m",
        )
        assert result["success"] and result["is_demo"]
        assert not successful_observation("metric", result)
        assert result["latest"] == samples.get(end)
        assert result["data_status"] == ("available" if end in samples else "stale")
        expected_points = [(i, samples[i]) for i in range(start, end + 1, STEP) if i in samples]
        actual_points = [
            (int(datetime.fromisoformat(p["timestamp"]).timestamp()), p["value"])
            for p in result["data_points"]
        ]
        assert actual_points == expected_points
        observed.update(t for t, _ in actual_points)
    assert observed == set(samples)
    return len(windows), len(ranges), len(gaps)


@asynccontextmanager
async def _server(monkeypatch, data):
    docker = local_docker()
    owner = uuid4().hex[:16]
    with local_container(
        docker,
        owner,
        "metrics",
        IMAGE,
        9090,
        {},
        options=(
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--mount",
            "type=volume,destination=/prometheus",
            "--env",
            "TMPDIR=/prometheus",
            "--entrypoint",
            "/bin/sh",
        ),
        args=("-ec", _START),
    ) as (identity, address):
        await asyncio.to_thread(
            docker.run,
            ["exec", "-i", identity, "/bin/sh", "-ec", _IMPORT],
            input_text=data,
            timeout=300,
        )
        base = "http://" + address
        monkeypatch.setattr(config, "prometheus_base_url", base)
        async with httpx.AsyncClient(
            base_url=base, trust_env=False, headers={"Accept-Encoding": "identity"}
        ) as client:
            await _ready(client)
            yield client
    assert not docker.run(["ps", "-aq", "--filter", f"label=oncall.replay.owner={owner}"]).strip()


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("ONCALL_DOCKER_TESTS") != "1" or not os.getenv("ONCALL_PUBLIC_SIGNAL_CACHE"),
    reason="Requires local Docker and the verified public research cache",
)
async def test_pinned_cpu_series_round_trip_real_prometheus(monkeypatch):
    series, data = _openmetrics(Path(os.environ["ONCALL_PUBLIC_SIGNAL_CACHE"]))
    entries = {
        key: {
            "metrics": {"cpu": f'sum by (environment) (oncall_process_cpu_percent{{job="{key}"}})'}
        }
        for key in series
    }
    monkeypatch.setattr(
        monitor,
        "service_catalog",
        SimpleNamespace(
            list_services=lambda: entries, resolve_name=lambda name: (name, entries[name])
        ),
    )
    async with _server(monkeypatch, data) as client:
        totals = [
            await _roundtrip(client, label, entries[label]["metrics"]["cpu"], sample)
            for label, sample in series.items()
        ]
        assert tuple(map(sum, zip(*totals, strict=True))) == (1318, 58, 8)


def _shop_counters(minutes):
    counters = [0] * len(CODES)
    lines = ["# TYPE oncall_http_requests counter"]

    def emit(instant):
        for code, count in zip(CODES, counters, strict=True):
            metric = f'oncall_http_requests_total{{job="shop",environment="public-replay",status="{code}"}}'
            lines.append(f"{metric} {count} {instant}")

    # Include a baseline strictly inside the left-open 24h range. The first
    # minute includes the first request. Every right edge has an exact reading.
    emit(FIRST - 0.5)
    for i, row in enumerate(minutes, start=1):
        counters = [v + n for v, n in zip(counters, row, strict=True)]
        emit(FIRST + 60 * i - 1)
    assert FIRST + 60 * len(minutes) - 1 == LAST
    # A separate test job deliberately shares a name across origins.
    for environment in ("prod-fixture", "public-replay"):
        for instant, count in [(FIRST - 0.5, 0), (LAST, 10)]:
            lines.append(
                f'oncall_http_requests_total{{job="mixed",status="200",environment="{environment}"}} {count} {instant}'
            )
    lines.append("# EOF")
    return "\n".join(lines) + "\n"


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("ONCALL_DOCKER_TESTS") != "1", reason="Requires pinned local Prometheus image"
)
async def test_real_http_availability_and_monitoring_are_isolated(monkeypatch):
    minutes = load_minutes()
    expected = report(minutes)["day"]
    entry = {
        "slo": {"availability": {**POLICY.model_dump(), "counter": "oncall_http_requests_total"}}
    }
    monkeypatch.setattr(
        monitor,
        "service_catalog",
        SimpleNamespace(
            list_services=lambda: {"shop": entry}, resolve_name=lambda name: (name, entry)
        ),
    )
    async with _server(monkeypatch, _shop_counters(minutes)) as client:
        # Only adjust the evaluation clock in the test transport. The query,
        # service catalog, parser, launch and TSDB are the real implementation.
        original = httpx.AsyncHTTPTransport.handle_async_request

        async def at_end(transport, request):
            assert request.url.host == "127.0.0.1"
            if request.url.path == "/api/v1/query":
                request.url = request.url.copy_add_param("time", str(LAST))
            return await original(transport, request)

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", at_end)
        data = await reliability.availability("shop", entry, 1)
        assert data["state"] == "demo" and data["is_demo"]
        assert data["total"] == pytest.approx(expected["total"], abs=1e-6)
        assert data["by_class"] == pytest.approx(expected["classes"], abs=1e-6)
        assert data["special_statuses"] == pytest.approx({"444": 47588, "499": 368}, abs=1e-6)
        assert data["remaining"] is None and data["burn"] is None
        assert data["actual"] == 100 and data["bad"] == 0
        mixed = await reliability.availability("mixed", entry, 1)
        assert mixed == {"state": "unavailable", "reason": "mixed_sources", "is_demo": True}
        # The default monitor expressions must preserve provenance even
        # without a service-specific override. Absence of a 5xx time series
        # with observed positive traffic represents zero errors, not no data.
        for metric in ("request_rate", "error_rate"):
            observation = await asyncio.to_thread(
                monitor._query_service_metric,
                "shop",
                metric,
                datetime.fromtimestamp(LAST - 1800, UTC).isoformat(),
                datetime.fromtimestamp(LAST, UTC).isoformat(),
                "1m",
            )
            assert observation["success"] and observation["data_status"] == "available"
            assert observation["is_demo"] and not successful_observation("metric", observation)
            assert len(observation["data_points"]) == 31
            if metric == "request_rate":
                # Five scrape instants, four successive one-minute deltas.
                expected_rate = sum(map(sum, minutes[-4:])) / 240
                assert observation["latest"] == pytest.approx(expected_rate)
            else:
                assert all(point["value"] == 0 for point in observation["data_points"])
                assert observation["latest_request_rate"] > 0
        # Compare every counter delta against its original one-minute bucket.
        response = await client.get(
            "/api/v1/query_range",
            params={
                "query": 'oncall_http_requests_total{job="shop"}',
                "start": FIRST + 59,
                "end": LAST,
                "step": 60,
            },
        )
        response.raise_for_status()
        rows = response.json()["data"]["result"]
        assert len(rows) == len(CODES)
        by_code = {row["metric"]["status"]: row["values"] for row in rows}
        assert set(by_code) == set(CODES)
        for column, code in enumerate(CODES):
            previous = 0
            for i, (sample, minute) in enumerate(zip(by_code[code], minutes, strict=True)):
                assert sample[0] == FIRST + 59 + 60 * i
                current = float(sample[1])
                assert current - previous == minute[column]
                previous = current
