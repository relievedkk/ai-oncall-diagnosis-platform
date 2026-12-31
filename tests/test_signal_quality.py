"""Real-path regressions for missing data, repeated samples and untrusted responses."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest

from app.agent.aiops.replanner import _find_empty_alert_scan
from app.core.evidence import decode_evidence_result, successful_observation
from app.core.log_signals import select_service_errors
from app.core.metric_series import MAX_BYTES, recent_change
from app.core.production_evidence import evidence_metadata
from app.services import health_inspection, observability
from app.services.health_inspection import _metric_summary
from app.tools import query_metrics_alerts as alerts, service_observability as logs
from mcp_servers import monitor_server as monitor

START = 1_700_000_000
STEP = 300
END = START + 30 * STEP


def matrix(*sequences):
    return {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [
                {"metric": {"instance": str(i)}, "values": seq} for i, seq in enumerate(sequences)
            ],
        },
    }


def execute(monkeypatch, name, payload, *, traffic=None, end=END):
    def respond(request):
        assert request.headers["accept-encoding"] == "identity"
        assert request.url.params["limit"] == "33"
        if isinstance(payload, httpx.Response):
            return payload
        value = payload
        if name == "error_rate" and 'status=~"5.."' not in request.url.params["query"]:
            value = traffic if traffic is not None else matrix([[END, "12"]])
        return httpx.Response(200, json=value)

    real = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real(**kw, transport=httpx.MockTransport(respond))
    )
    return monitor._query_service_metric(
        "ai-oncall-agent",
        name,
        datetime.fromtimestamp(START, UTC).isoformat(),
        datetime.fromtimestamp(end, UTC).isoformat(),
        "5m",
    )


@pytest.mark.parametrize(
    "metric,left,right,expected",
    [
        ("up", 1, 0, 0),
        ("up", 1, 1, 1),
        ("latency_p95", 0.93, 0.32, 0.93),
        ("error_rate", 0.63, 0.53, 0.63),
        ("request_rate", 144, 89, 233),
        ("cpu", 77, 88, 165),
        ("memory", 124, 113, 237),
    ],
)
def test_dashboard_and_agent_share_reduction(monkeypatch, metric, left, right, expected):
    data = matrix([[END, left]], [[END, right]])
    board = observability._summarize(metric, data, START, STEP)
    result = execute(monkeypatch, metric, data)
    assert result["data_status"] == board["status"] == "available"
    assert result["latest"] == board["latest"] == expected
    assert result["missing_slots"] == 30
    if metric == "up" and not expected:
        assert "至少一个" in _metric_summary(metric, result)


@pytest.mark.parametrize(
    "samples,state",
    [
        (([[END - STEP, 1]],), "stale"),
        (([[END - STEP, 1], [END, "NaN"]],), "stale"),
        (([[END, 1]], [[END - STEP, 1]]), "partial"),
        (([[END, "+Inf"]],), "no_data"),
    ],
)
def test_old_and_partial_samples_are_not_current_evidence(monkeypatch, samples, state):
    result = execute(monkeypatch, "up", matrix(*samples))
    assert result["data_status"] == state and result["latest"] is None
    assert "在线" not in _metric_summary("up", result)
    assert not successful_observation("metric", result)
    assert not decode_evidence_result({"result": result})["success"]


@pytest.mark.parametrize(
    "data",
    [
        matrix([[END, 1], [str(END), 1]]),
        matrix([[END, 1], [END, 0]]),
        matrix([[END + 1, 1]]),
        matrix([[True, 1]]),
        matrix([[END, True]]),
        matrix([[END, 2]]),
        matrix([[END, "bad"]]),
        matrix([[END, -1]]),
        {"status": "success", "data": {"resultType": "matrix"}},
        {"status": "success", "data": {"resultType": "vector", "result": []}},
        {"status": "error", "error": "sensitive private error"},
        {
            "status": "success",
            "data": {
                "resultType": "matrix",
                "result": [
                    {"metric": {"node": "one"}, "values": [[END, 1]]},
                    {"metric": {"node": "one"}, "values": [[END, 0]]},
                ],
            },
        },
    ],
)
def test_invalid_or_duplicate_points_never_sum(monkeypatch, data):
    result = execute(monkeypatch, "up", data)
    assert result["success"] is False and result["data_status"] == "query_failed"
    assert "sensitive" not in str(result)
    with pytest.raises(ValueError):
        observability._summarize("up", data, START, STEP)


@pytest.mark.parametrize(
    "transport",
    [
        lambda: httpx.Response(200, content=b"x" * (MAX_BYTES + 1)),
        lambda: httpx.Response(307, headers={"Location": "https://example.invalid/untrusted"}),
        lambda: httpx.Response(401, text="Do not repeat"),
    ],
)
def test_metric_transport_failure_is_bounded(monkeypatch, transport):
    result = execute(monkeypatch, "cpu", transport())
    assert result["success"] is False
    assert "untrusted" not in str(result)
    assert "Do not repeat" not in str(result)


def test_stale_zero_is_not_new_evidence_of_idle_traffic(monkeypatch):
    result = execute(
        monkeypatch, "error_rate", matrix([[END, 0.2]]), traffic=matrix([[END - STEP, 0]])
    )
    assert result["data_status"] != "no_traffic" and result["latest_request_rate"] is None


def test_window_change_has_no_filled_gaps_or_infinite_percent():
    assert recent_change([2.0] * 11 + [8.0] * 3) is None
    assert recent_change([2.0] * 24 + [None, 8.0, 8.0]) is None
    assert recent_change([0.0] * 24 + [1.0] * 3)["change_percent"] is None
    assert recent_change([2.0] * 24 + [8.0, 8.0, 1.0])["change_percent"] == 300
    assert recent_change([2.0] * 24 + [2.0, 2.0, 99.0])["change_percent"] == 0


@pytest.mark.parametrize(
    "body",
    [
        {"status": "success", "data": {}},
        {"status": "success", "data": {"alerts": {}}},
        {"status": "success", "data": {"alerts": ["broken"]}},
        {"status": "success", "data": {"alerts": [{}]}},
        {"status": "success", "data": {"alerts": []}, "warnings": ["incomplete"]},
        {"status": "error", "error": "secret-content"},
        [],
        None,
    ],
)
def test_no_false_empty_scan_for_bad_prometheus_body(body):
    result = json.loads(alerts._alert_response(body))
    assert result["success"] is False and "total" not in result
    assert "secret-content" not in str(result)
    assert _find_empty_alert_scan([{"source": "query_prometheus_alerts", "result": result}]) is None


async def test_metric_alert_request_uses_only_valid_explicit_empty_list(monkeypatch):
    def handler(request):
        assert request.url.path.endswith("/api/v1/alerts")
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, json={"status": "success", "data": {"alerts": []}})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(handler))
    )
    result = json.loads(await alerts.query_prometheus_alerts.ainvoke({}))
    assert result["alerts"] == [] and result["total"] == 0
    assert (
        _find_empty_alert_scan([{"source": "query_prometheus_alerts", "result": result}])
        is not None
    )


def test_replica_priority_separates_instances_and_keeps_firing():
    a = {"labels": {"alertname": "Latency", "instance": "a"}, "state": "firing"}
    b = {"labels": {"alertname": "Latency", "instance": "b"}, "state": "pending"}
    replica = {**a, "state": "pending"}
    for inputs in ([a, b, replica], [replica, b, a]):
        result = json.loads(
            alerts._alert_response({"status": "success", "data": {"alerts": inputs}})
        )
        assert result["total"] == 2
        assert result["state_counts"] == {"firing": 1, "pending": 1}


def test_grouping_respects_service_and_severity_but_ignores_variable_ids():
    sample = {"service": "checkout", "level": "error", "message": "order 123456 status 503"}
    rows = [
        sample,
        {**sample, "message": "order 123457 status 503"},
        {**sample, "message": "order 123456 status 404"},
        {**sample, "service": "other"},
        {**sample, "level": "INFO", "message": "ERROR"},
    ]
    matched, stats = select_service_errors(rows, "checkout", 20)
    assert matched == rows[:3]
    assert stats == {
        "level_counts": {"ERROR": 3},
        "pattern_count": 2,
        "largest_pattern": 2,
        "excluded_count": 2,
    }
    assert "123456" not in str(stats)


async def test_real_cls_results_are_rechecked_without_exposing_other_tenants(monkeypatch):
    rows = [
        {"service": "private-service", "level": "ERROR", "message": "private-body"},
        {"service": "checkout", "level": "INFO", "message": "ERROR handling enabled"},
        {"service": "checkout", "level": "ERROR", "message": "deadline"},
    ]

    async def search(params):
        payload = {
            "Response": {
                "Results": [{"LogJson": json.dumps(row)} for row in rows],
                "ListOver": False,
            }
        }
        return [{"type": "text", "text": json.dumps(payload)}]

    async def get_tools(**kwargs):
        return [SimpleNamespace(name="SearchLog", ainvoke=search)]

    async def client():
        return SimpleNamespace(get_tools=get_tools)

    entry = {"cls": {"region": "ap-test", "topic_id": "test-only"}}
    monkeypatch.setattr(
        logs,
        "service_catalog",
        SimpleNamespace(
            resolve_name=lambda name: (name, entry), list_services=lambda: {"checkout": entry}
        ),
    )
    monkeypatch.setattr(logs, "get_mcp_client_with_retry", client)
    result = await logs.query_service_logs.ainvoke({"service_name": "checkout"})
    assert result["returned_count"] == 1 and result["possibly_truncated"]
    assert result["excluded_count"] == 2 and "private-body" not in str(result)
    rows.pop()
    result = await logs.query_service_logs.ainvoke({"service_name": "checkout"})
    assert not result["success"] and "private-body" not in str(result)


@pytest.mark.parametrize("location", ["response", "data", "series", "labels", "traffic"])
def test_demo_metric_flags_survive_transformation_and_never_authorize(monkeypatch, location):
    payload = matrix([[END, "0.1"]])
    row = payload["data"]["result"][0]
    traffic = matrix([[END, "123"]])
    target = {
        "response": payload,
        "data": payload["data"],
        "series": row,
        "labels": row["metric"],
        "traffic": traffic["data"]["result"][0]["metric"],
    }[location]
    target["source"] = "synthetic"
    result = execute(monkeypatch, "error_rate", payload, traffic=traffic)
    assert result["success"] and result["is_demo"] and result["latest"] == 0.1
    assert not successful_observation("metric", result)
    assert evidence_metadata({"result": result}).invalid
    assert decode_evidence_result({"result": result})["success"] is False
    if location != "traffic":
        assert observability._summarize("error_rate", payload, START, STEP)["is_demo"]


@pytest.mark.parametrize(
    "marker",
    [
        {"environment": "public-replay"},
        {"source": "synthetic"},
        {"is_demo": True},
        {"environment": "local-demo"},
        {"data_source": "public_replay"},
    ],
)
def test_mock_empty_alerts_cannot_clear_a_production_incident(marker):
    result = json.loads(
        alerts._alert_response({"status": "success", "data": {"alerts": [], **marker}})
    )
    assert result["success"] and result["total"] == 0 and result["is_demo"]
    assert _find_empty_alert_scan([{"source": "query_prometheus_alerts", "result": result}]) is None
    assert evidence_metadata({"result": {"status": "ok", "labels": marker}}).invalid


def test_oversized_alert_table_keeps_only_safe_counts_no_raw_preview():
    items = [
        {
            "labels": {"alertname": "A", "pod": str(i)},
            "state": "pending",
            "annotations": {"summary": "no-preview-please"},
        }
        for i in range(140)
    ]
    items[0]["labels"]["environment"] = "local-demo"
    items[1]["state"] = "firing"
    result = json.loads(alerts._alert_response({"status": "success", "data": {"alerts": items}}))
    assert not result["success"] and result["truncated"] and result["is_demo"]
    assert result["total"] == 140 and result["state_counts"] == {"pending": 139, "firing": 1}
    assert "alerts" not in result and "no-preview-please" not in str(result)
    assert _find_empty_alert_scan([{"source": "query_prometheus_alerts", "result": result}]) is None


def test_cls_errors_cannot_be_hidden_in_a_successful_inner_layer():
    for item in [
        {"success": False, "Response": {"Results": []}},
        {"error": "unavailable", "Response": {"Results": []}},
        {"Response": {"Results": [], "ListOver": "false"}},
        {"Response": {"Results": [], "success": "false"}},
    ]:
        with pytest.raises(ValueError):
            logs._log_records(item, local=False)


@pytest.mark.parametrize("location", ["outer", "inner", "log", "oversize"])
async def test_official_log_adapter_preserves_demo_provenance(monkeypatch, location):
    row = {
        "service": "checkout",
        "level": "ERROR",
        "message": "oversized " * 2000 if location == "oversize" else "deadline",
    }
    if location in ("log", "oversize"):
        row["environment"] = "public-replay"
    body = {"Response": {"Results": [{"LogJson": json.dumps(row)}]}}
    if location == "outer":
        body["source"] = "synthetic"
    elif location == "inner":
        body["Response"]["is_demo"] = True

    async def search(params):
        return [{"type": "text", "text": json.dumps(body)}]

    async def get_tools(**kwargs):
        return [SimpleNamespace(name="SearchLog", ainvoke=search)]

    async def client():
        return SimpleNamespace(get_tools=get_tools)

    entry = {"cls": {"region": "ap-test", "topic_id": "test-only"}}
    monkeypatch.setattr(
        logs,
        "service_catalog",
        SimpleNamespace(
            resolve_name=lambda name: (name, entry), list_services=lambda: {"checkout": entry}
        ),
    )
    monkeypatch.setattr(logs, "get_mcp_client_with_retry", client)
    monkeypatch.setattr(alerts.config, "tool_result_max_bytes", 1024)
    result = await logs.query_service_logs.ainvoke({"service_name": "checkout"})
    assert result["is_demo"] and result["returned_count"] == result["pattern_count"] == 1
    assert result["success"] is (location != "oversize")
    if location == "oversize":
        assert result["truncated"] and "oversized" not in str(result)
    assert not successful_observation("log", result)


@pytest.mark.parametrize(
    "extra",
    [
        {"data_status": "no_data"},
        {"data_status": "unknown"},
        {"data_points": [{}]},
        {"data_points": [{"value": True}]},
        {"data_points": [None]},
        {"data_points": [{"value": float("nan")}]},
        {"latest": 0},
        {"latest": None},
        {"data_points": [{"value": 10**600}]},
        {"truncated": True},
    ],
)
def test_malformed_last_point_never_appears_online(extra):
    observed = _metric_summary("up", {"success": True, "data_points": [{"value": 1}], **extra})
    assert "在线" not in observed and "不能判断" in observed


async def test_one_bad_tool_does_not_abort_full_health_report(monkeypatch):
    monkeypatch.setattr(
        health_inspection, "service_catalog", SimpleNamespace(list_services=lambda: {"orders": {}})
    )

    async def metric(args):
        if args["metric"] == "cpu":
            raise ConnectionError("private-URL-and-credentials")
        return [
            {
                "type": "text",
                "is_demo": True,
                "text": json.dumps(
                    {"success": True, "data_points": [{"value": 1}], "statistics": None}
                ),
            }
        ]

    async def get_tools(**kwargs):
        return [SimpleNamespace(name="query_service_metric", ainvoke=metric)]

    async def client():
        return SimpleNamespace(get_tools=get_tools)

    async def missing(args):
        return {"success": True, "query": {}}

    monkeypatch.setattr(health_inspection, "get_mcp_client_with_retry", client)
    monkeypatch.setattr(health_inspection, "query_service_logs", SimpleNamespace(ainvoke=missing))
    report = await health_inspection.inspect_registered_services()
    assert "指标含演练数据" in report and "CPU | 查询失败" in report
    assert "近期异常日志 | 查询失败" in report and "private-URL" not in report
