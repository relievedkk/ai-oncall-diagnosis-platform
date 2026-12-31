from datetime import UTC, datetime, timedelta

import pytest

from mcp_servers import monitor_server as monitor

SERVICE = "ai-oncall-agent"


@pytest.fixture
def windows(monkeypatch):
    recorded = []

    def read(promql, start, end, step):
        recorded.append((start, end, step))
        return {"status": "success", "data": {"resultType": "matrix", "result": []}}

    monkeypatch.setattr(monitor, "_query_range", read)
    return recorded


@pytest.mark.parametrize(
    "tool,args,minutes",
    [
        (monitor.query_service_metric, ("latency_p95",), 15),
        (monitor.query_cpu_metrics, (), 1),
        (monitor.query_memory_metrics, (), 1440),
    ],
)
async def test_recent_metrics_use_bounded_utc_window(tool, args, minutes, windows):
    registered = await monitor.mcp.get_tool(tool.__name__)
    field = registered.parameters["properties"]["lookback_minutes"]
    integer = next(option for option in field["anyOf"] if option["type"] == "integer")
    assert (integer["minimum"], integer["maximum"]) == (1, 1440)

    before = datetime.now(UTC).replace(microsecond=0)
    result = tool(SERVICE, *args, lookback_minutes=minutes)
    assert result["success"]
    [(start, end, step)] = windows
    assert start.tzinfo is UTC and end.tzinfo is UTC
    assert before <= end <= datetime.now(UTC)
    assert end - start == timedelta(minutes=minutes)
    assert result["time_range"] == {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "step_seconds": step,
    }


@pytest.mark.parametrize("minutes", [0, -1, 1441, True, 2.5, "15"])
def test_invalid_relative_windows_never_reach_prometheus(minutes, windows):
    with pytest.raises(ValueError, match="lookback_minutes"):
        monitor.query_service_metric(SERVICE, "up", lookback_minutes=minutes)
    assert not windows


@pytest.mark.parametrize("key", ["start_time", "end_time"])
def test_relative_and_absolute_windows_are_exclusive(key, windows):
    with pytest.raises(ValueError, match="cannot be combined"):
        monitor.query_service_metric(
            SERVICE, "up", lookback_minutes=15, **{key: "2026-10-10T01:02:03Z"}
        )
    assert not windows


def test_explicit_and_default_windows_preserve_previous_semantics(windows):
    start = datetime(2026, 10, 10, tzinfo=UTC)
    end = start + timedelta(minutes=10)
    monitor.query_service_metric(SERVICE, "up", start.isoformat(), end.isoformat(), "30s")
    monitor.query_service_metric(SERVICE, "up")
    assert windows[0] == (start, end, 30)
    assert windows[1][1] - windows[1][0] == timedelta(hours=1)
