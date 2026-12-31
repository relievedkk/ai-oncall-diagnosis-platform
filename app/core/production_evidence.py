"""Deterministic production checks. Do not infer causal direction from raw text."""

import json
from dataclasses import dataclass, field
from datetime import datetime

from app.core.evidence import decode_evidence_result, evidence_response_layers, is_demo_source


@dataclass
class EvidenceMetadata:
    services: set[str] = field(default_factory=set)
    instances: set[str] = field(default_factory=set)
    markers: set[str] = field(default_factory=set)
    invalid: bool = False


def evidence_metadata(item: dict) -> EvidenceMetadata:
    """Inspect attribution on wrappers and on individual records, including CLS JSON."""
    info = EvidenceMetadata()

    def collect(value, depth=0):
        if depth > 16:
            info.invalid = True
            return
        if isinstance(value, list):
            for child in value:
                collect(child, depth + 1)
        if not isinstance(value, dict):
            return
        for key in ("instance", "instance_id"):
            instance = value.get(key)
            if isinstance(instance, str) and instance.strip():
                info.instances.add(instance.strip())
        for key in ("service", "service_name", "target_service"):
            name = value.get(key)
            if isinstance(name, str) and name.strip():
                info.services.add(name.strip())
            elif name is not None and not isinstance(name, str):
                info.invalid = True
        for key in ("provenance", "source", "data_source", "data_status"):
            marker = value.get(key)
            candidates = marker.values() if isinstance(marker, dict) else (marker,)
            info.markers.update(v.strip().casefold() for v in candidates if isinstance(v, str))
        if is_demo_source(value) or any(value.get(k) for k in ("is_demo", "demo", "truncated")):
            info.invalid = True
        for key, child in value.items():
            if key == "LogJson" and isinstance(child, str):
                try:
                    child = json.loads(child)
                except (ValueError, RecursionError):
                    info.invalid = True
            if isinstance(child, (dict, list)):
                collect(child, depth + 1)

    layers = evidence_response_layers(item)
    if not layers:
        info.invalid = True
        return info
    for layer in layers:
        if "success" in layer and layer["success"] is not True:
            info.invalid = True
        # Strings inside MCP blocks have already been decoded as separate layers.
        collect(layer)
    info.invalid |= bool(info.markers & {"demo", "example", "sample", "fallback_demo"})
    return info


def _instant(value):
    if not isinstance(value, str):
        return value
    time = datetime.fromisoformat(value.replace("Z", "+00:00"))
    # Preserve local naive timestamps rather than silently assuming the server's zone.
    return time.timestamp() if time.tzinfo else time.isoformat()


def _metric_name(item, payload):
    query = item.get("query")
    name = payload.get("metric") or (query.get("metric") if isinstance(query, dict) else "")
    return name.strip().casefold() if isinstance(name, str) else ""


def _conflicting_points(observations):
    """Compare only like-for-like samples. A changing value over time is expected."""
    first, conflicts = {}, set()
    for ref, (item, payload) in observations.items():
        if item["evidence_type"] != "metric":
            continue
        for point in payload["data_points"]:
            metric = point.get("metric") or _metric_name(item, payload)
            if not metric:
                continue
            series = json.dumps(
                [
                    metric,
                    payload.get("unit"),
                    payload.get("promql"),
                    payload.get("labels"),
                    payload.get("instance"),
                    point.get("labels"),
                    point.get("instance"),
                ],
                sort_keys=True,
                default=str,
            )
            key = series, _instant(point["timestamp"])
            value = float(point["value"])
            old_value, old_ref = first.setdefault(key, (value, ref))
            if old_value != value:
                conflicts.update((old_ref, ref))
    return sorted(conflicts)


def _add(report, section, value):
    if value not in report[section]:
        report[section] = [value, *report[section]][:32]


def validate_production_cause(report, table, observed, target_service, issue):
    """Check single-cause consistency, including counterevidence omitted by the model."""
    root = report["root_cause_service"]
    fault = report["fault_type"]
    confirmed = report["outcome"] == "diagnosed"
    direct, instances = {}, {}
    for ref, item in table.items():
        kind = item.get("evidence_type")
        if kind not in ("metric", "log"):
            continue
        if ref not in observed:
            # A failed attempt followed by a successful retry is not a data gap.
            if item.get("success") is not False:
                label = "指标" if kind == "metric" else "日志"
                _add(
                    report,
                    "limitations",
                    f"存在不可采信或无数据的{label}查询，不能据此判断已恢复。",
                )
                _add(
                    report,
                    "next_checks",
                    f"核对{label}来源、目标服务与故障时间窗，再补查原始观测。",
                )
            continue
        payload = decode_evidence_result(item)
        # A request parameter is not an attribution by the responding provider.
        attribution = evidence_metadata({k: v for k, v in item.items() if k != "query"})
        layers = evidence_response_layers(item)
        if (
            attribution.services == {root or target_service}
            and layers
            and layers[-1].get("success") is True
        ):
            direct[ref] = item, payload
            if attribution.instances:
                instances[ref] = attribution.instances

    conflicts = _conflicting_points(direct)
    if conflicts:
        issue("同一指标、相同时间点出现不同读数，无法确定可信值。")
        _add(
            report,
            "observations",
            {
                "text": "同一时刻的指标读数冲突，需核对原始时序。",
                "evidence_refs": conflicts[:32],
            },
        )
        _add(report, "next_checks", "核对指标标签、采集副本和原始时间戳，再复查冲突读数。")
    if not confirmed:
        return

    if fault.casefold() in {"unknown", "n/a", "未知", "不确定"}:
        issue("尚未确认具体故障机理。")
    if target_service and root and root != target_service:
        issue("根因服务超出当前任务的目标范围。")
        _add(report, "next_checks", "按任务指定服务重新查询，其他服务需单独核实。")
    selected = root, fault
    for row in (*report["hypotheses"], *report["candidate_comparisons"]):
        candidate = row["service"], row["fault_type"]
        overlap = set(row["supporting_refs"]).intersection(row["opposing_refs"])
        if overlap:
            issue("同一证据同时列为同一假设的支持和反证。")
        if row["status"] == "supported" and candidate != selected:
            issue("存在尚未排除的竞争根因，不能确认单一结论。")
        if candidate == selected and (row["status"] == "rejected" or row["opposing_refs"]):
            issue("所选根因仍有反证或排除记录。")
            _add(
                report,
                "next_checks",
                "逐条核对反证与支持证据的服务、时窗和故障机理，排除竞争解释。",
            )

    cause = set(report["cause_evidence_refs"])
    support = set(cause)
    for row in report["hypotheses"]:
        if row["status"] == "supported":
            support.update(row["supporting_refs"])
    for ref in support & observed:
        if table[ref].get("evidence_type") == "alert":
            labels = evidence_metadata(table[ref]).instances
            if labels:
                instances[ref] = labels
    scoped = [instances[ref] for ref in support if ref in instances]
    if scoped and not set.intersection(*scoped):
        issue("根因引用的观测来自不同实例，无法相互印证。")
        _add(report, "next_checks", "按告警实例重新查询同一时间窗的指标和日志，分别核实各实例。")
    matching = {
        ref
        for row in report["hypotheses"]
        if (row["service"], row["fault_type"]) == selected
        and row["status"] == "supported"
        and row["description"].strip()
        for ref in row["supporting_refs"]
        if ref in cause and ref in direct
    }
    if not matching:
        issue("根因与对应假设缺少共同引用的同服务指标或日志。")
        _add(
            report,
            "next_checks",
            "补查带服务标识的原始指标或日志，并在根因与对应假设中引用同一观测。",
        )
        return
    # Only reject explicit known mismatches. Unitless values and free-text logs
    # cannot establish a universal severity threshold or prove causation.
    metric_for_fault = {"cpu": "cpu", "mem": "memory", "memory": "memory", "delay": "latency_p95"}
    expected = metric_for_fault.get(fault.casefold())
    metrics = {_metric_name(*direct[ref]) for ref in matching}
    if expected and "" not in metrics and expected not in metrics:
        issue("引用指标与声明的故障机理不符。")
        _add(report, "next_checks", "查询与候选故障机理直接相关的指标，并与异常前基线比较。")


def downgrade_production_claim(report):
    """Keep hypotheses and opposing references for review without presenting a verdict."""
    report.update(
        summary="现有观测无法确认唯一根因，请核对以下证据和补查建议。",
        root_cause_service="",
        fault_type="unknown",
        diagnosis_complete=False,
    )
    for row in (*report["hypotheses"], *report["candidate_comparisons"]):
        if row["status"] == "supported":
            row["status"] = "unverified"
    if not report["next_checks"]:
        _add(report, "next_checks", "补查同服务、同一故障窗口的独立观测，并排除其他候选机理。")
    if not report["termination_reason"] or report["termination_reason"] == "sufficient_evidence":
        report["termination_reason"] = "incomplete_diagnosis"


def permits_proposal(report, service: str) -> bool:
    """This gate only allows submitting a proposal for independent policy review."""
    return bool(
        service
        and isinstance(report, dict)
        and report.get("diagnosis_complete") is True
        and report.get("outcome") == "diagnosed"
        and report.get("root_cause_service") == service
        and report.get("cause_evidence_refs")
        and not report.get("validation_issues")
    )
