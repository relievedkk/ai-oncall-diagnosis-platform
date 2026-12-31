"""Pure, bounded diagnosis reports and task-local evidence validation.

An accepted reference proves provenance and usable data, not causality. Runtime
ownership, context and termination remain the responsibility of the caller.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sys
from copy import deepcopy
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field

from app.core.diagnostic_evidence import DiagnosisEvidencePolicy
from app.core.evidence import decode_evidence_result, valid_evidence
from app.core.production_evidence import (
    downgrade_production_claim,
    evidence_metadata,
    validate_production_cause,
)
from app.core.confidence import (
    CALIBRATION_VERSION,
    DEFAULT_ABSTAIN_THRESHOLD,
    calibrate_result,
)
from oncall_logging.redaction import make_redactor

Outcome = Literal[
    "diagnosed",
    "insufficient_evidence",
    "budget_exhausted",
    "dependency_failed",
    "no_active_alerts",
    "legacy_unverified",
]
Text = Annotated[str, Field(max_length=2000)]
Ref = Annotated[str, Field(max_length=160)]
References = Annotated[list[Ref], Field(max_length=32)]
TextList = Annotated[list[Text], Field(max_length=32)]
_OUTCOMES = {
    "diagnosed",
    "insufficient_evidence",
    "budget_exhausted",
    "dependency_failed",
    "no_active_alerts",
    "legacy_unverified",
}
_AUTHORITY = {"budget_exhausted", "dependency_failed", "no_active_alerts"}
_SECRET_NAME = re.compile(r"password|secret|api.?key|token|authorization|cookie", re.I)
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
    re.S | re.I,
)


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Text
    evidence_refs: References = Field(default_factory=list)


class Hypothesis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: Text
    service: Text = Field(default="", description="该假设指向的单一服务；未知时为空")
    fault_type: Text = Field(default="unknown", description="该假设指向的故障机理")
    supporting_refs: References = Field(default_factory=list)
    opposing_refs: References = Field(default_factory=list)
    status: Literal["supported", "unverified", "rejected"] = "unverified"


class DiagnosisResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    outcome: Outcome = "insufficient_evidence"
    summary: Text = ""
    root_cause_service: Text = Field(default="", description="明确的根因服务，未知时为空")
    fault_type: Text = Field(
        default="unknown", description="故障机理类型；无法区分原因与症状时必须unknown"
    )
    cause_evidence_refs: References = Field(default_factory=list)
    diagnosis_complete: bool = False
    candidate_comparisons: list[Hypothesis] = Field(
        default_factory=list,
        max_length=8,
        description="比较候选服务与竞争机理，分别说明支持、反证、排除理由及不确定性",
    )
    affected_services: TextList = Field(default_factory=list)
    observations: list[Observation] = Field(default_factory=list, max_length=32)
    hypotheses: list[Hypothesis] = Field(default_factory=list, max_length=16)
    missing_evidence: TextList = Field(default_factory=list)
    next_checks: TextList = Field(default_factory=list)
    limitations: TextList = Field(default_factory=list)
    validation_issues: TextList = Field(default_factory=list)
    termination_reason: Annotated[str, Field(max_length=500)] = ""
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    confidence_band: Literal["low", "medium", "high"] = "low"
    confidence_calibration: Annotated[str, Field(max_length=64)] = CALIBRATION_VERSION
    abstention_reason: Annotated[str, Field(max_length=500)] = ""


def reference_evidence(evidence: list[dict], task_scope: str) -> list[dict]:
    """Copy evidence, retaining checkpoint refs and deriving scoped legacy IDs.

    New observations should receive uuid4 at collection time. This helper only
    supplies deterministic compatibility IDs for checkpoints predating that path.
    An existing foreign task scope is deliberately never overwritten.
    """
    result = []
    for index, item in enumerate(evidence):
        if not isinstance(item, dict):
            continue
        copied = deepcopy(item)
        if not copied.get("evidence_ref"):
            encoded = json.dumps(item, sort_keys=True, ensure_ascii=False, default=str)
            digest = hashlib.sha256(encoded.encode()).hexdigest()
            copied["evidence_ref"] = "legacy-" + str(
                uuid5(NAMESPACE_URL, f"oncall:{task_scope}:{index}:{digest}")
            )
        copied.setdefault("task_scope", task_scope)
        result.append(copied)
    return result


def _redact(value: str) -> str:
    # Reuse the shared boundary when loaded, without importing configuration or
    # requiring provider credentials in the standalone replay process.
    boundary = sys.modules.get("app.core.data_safety")
    if boundary is not None and hasattr(boundary, "redact_sensitive"):
        return boundary.redact_sensitive(value)
    secrets = [value for key, value in os.environ.items() if _SECRET_NAME.search(key)]
    value = _PRIVATE_KEY.sub("[REDACTED]", value)
    value = re.sub(r"(?im)(\b(?:set-cookie|cookie)\s*:\s*)[^\r\n]+", r"\1[REDACTED]", value)
    return make_redactor(secrets)(value)


def _availability(item: dict, context: str, target_service: str) -> tuple[bool, bool, str]:
    metadata = evidence_metadata(item)
    if metadata.invalid:
        return False, False, "failed, truncated, demo or malformed evidence"
    if "synthetic_fixture" in metadata.markers and context == "production":
        return False, False, "synthetic_fixture unavailable in production"
    if target_service and metadata.services - {target_service}:
        return False, False, "evidence belongs to another service"
    payload = decode_evidence_result(item)
    kind = str(item.get("evidence_type", item.get("type", ""))).casefold().strip()
    if kind == "knowledge":
        usable = bool(payload and payload.get("success") is True and item.get("source"))
        return usable, False, "knowledge response failed" if not usable else ""
    usable = valid_evidence(item)
    return (
        usable,
        usable,
        "evidence is failed, demo, or lacks usable observations" if not usable else "",
    )


def normalize_result(
    raw: dict | None,
    evidence: list[dict],
    *,
    task_scope: str,
    target_service: str = "",
    context: str = "production",
    termination_reason: str = "",
    authority_outcome: str | None = None,
    require_complete: bool = False,
    service_catalog: tuple[str, ...] = (),
    require_comparison: bool = False,
    allowed_fault_types: tuple[str, ...] = (),
    evidence_policy: DiagnosisEvidencePolicy | None = None,
    enforce_abstention: bool = False,
    abstain_threshold: float = DEFAULT_ABSTAIN_THRESHOLD,
) -> dict:
    """Validate model claims against this task's evidence and executor facts."""
    if context not in {"production", "replay", "evaluation"}:
        raise ValueError("context must be production, replay, or evaluation")
    if authority_outcome is not None and authority_outcome not in _AUTHORITY:
        raise ValueError("authority_outcome must be an executor terminal outcome")
    if not 0.0 <= abstain_threshold <= 1.0:
        raise ValueError("abstain_threshold must be between 0 and 1")
    issues: list[str] = []

    def issue(message: str):
        if message not in issues and len(issues) < 32:
            issues.append(_redact(message)[:2000])

    def text(value, limit=2000):
        if not isinstance(value, str):
            issue("Non-string text discarded")
            return ""
        cleaned = _redact(value)
        if len(cleaned) > limit:
            issue("Report text truncated to contract limit")
        return cleaned[:limit]

    def items(value, limit=32):
        if not isinstance(value, list):
            issue("Non-list report field discarded")
            return []
        if len(value) > limit:
            issue("Report list truncated to contract limit")
        return value[:limit]

    source = raw if isinstance(raw, dict) else {}
    outcome = (
        source.get("outcome", "insufficient_evidence") if raw is not None else "legacy_unverified"
    )
    if not isinstance(outcome, str) or outcome not in _OUTCOMES:
        issue("Unknown report outcome")
        outcome = "insufficient_evidence"
    if outcome in _AUTHORITY and not authority_outcome:
        issue("Model output cannot establish executor terminal facts")
        outcome = "insufficient_evidence"
    table = {}
    conflicts = set()
    for item in reference_evidence(evidence, task_scope):
        ref = item.get("evidence_ref")
        if not isinstance(ref, str) or not ref or len(ref) > 160:
            issue("Invalid evidence identity")
            continue
        if ref in table and table[ref] != item:
            conflicts.add(ref)
        table[ref] = item
    available = {}
    observed = set()
    synthetic_used = False
    for ref, item in table.items():
        if ref in conflicts:
            available[ref] = (False, "conflicting duplicate evidence identity")
        elif item.get("task_scope") != task_scope:
            available[ref] = (False, "foreign task evidence")
        else:
            usable, observation, reason = _availability(item, context, target_service)
            available[ref] = usable, reason
            if observation:
                observed.add(ref)

    def refs(value):
        nonlocal synthetic_used
        valid = []
        for ref in items(value):
            if not isinstance(ref, str) or ref not in available:
                issue("Unknown evidence reference")
                continue
            usable, reason = available[ref]
            if not usable:
                issue(f"Invalid evidence reference {ref}: {reason}")
                continue
            if ref not in valid:
                valid.append(ref)
                if "synthetic_fixture" in json.dumps(table[ref], ensure_ascii=False, default=str):
                    synthetic_used = True
        return valid

    observations = []
    for item in items(source.get("observations", [])):
        if not isinstance(item, dict):
            issue("Malformed observation discarded")
            continue
        observations.append(
            {
                "text": text(item.get("text", "")),
                "evidence_refs": refs(item.get("evidence_refs", [])),
            }
        )
    hypotheses = []
    supported_observation = False
    for item in items(source.get("hypotheses", []), 16):
        if not isinstance(item, dict):
            issue("Malformed hypothesis discarded")
            continue
        supporting = refs(item.get("supporting_refs", []))
        opposing = refs(item.get("opposing_refs", []))
        status = item.get("status", "unverified")
        if not isinstance(status, str) or status not in {"supported", "unverified", "rejected"}:
            issue("Unknown hypothesis status")
            status = "unverified"
        if status == "supported" and not supporting:
            status = "unverified"
        description = text(item.get("description", ""))
        if status == "supported" and description.strip() and observed.intersection(supporting):
            supported_observation = True
        hypotheses.append(
            {
                "description": description,
                "service": text(item.get("service", "")).strip(),
                "fault_type": text(item.get("fault_type", "unknown")).strip() or "unknown",
                "supporting_refs": supporting,
                "opposing_refs": opposing,
                "status": status,
            }
        )
    root = text(source.get("root_cause_service", "")).strip()
    if service_catalog and root and root not in service_catalog:
        issue("Root cause must be a single catalog service; multiple candidates are not Top-1")
        root = ""
    comparisons = []
    for item in items(source.get("candidate_comparisons", []), 8):
        if isinstance(item, dict):
            comparisons.append(
                {
                    "description": text(item.get("description", "")),
                    "service": text(item.get("service", "")).strip(),
                    "fault_type": text(item.get("fault_type", "unknown")).strip() or "unknown",
                    "supporting_refs": refs(item.get("supporting_refs", [])),
                    "opposing_refs": refs(item.get("opposing_refs", [])),
                    "status": (
                        item.get("status")
                        if isinstance(item.get("status"), str)
                        and item.get("status") in {"supported", "rejected", "unverified"}
                        else "unverified"
                    ),
                }
            )
    fault_type = text(source.get("fault_type", "unknown")).strip() or "unknown"
    if allowed_fault_types and fault_type not in allowed_fault_types:
        issue("Fault type is outside the allowed vocabulary")
        fault_type = "unknown"
    result = {
        "schema_version": 1,
        "outcome": outcome,
        "summary": text(source.get("summary", "")),
        "root_cause_service": root,
        "candidate_comparisons": comparisons,
        "affected_services": [
            text(s)
            for s in items(source.get("affected_services", []))
            if not service_catalog or s in service_catalog
        ],
        "fault_type": fault_type,
        "cause_evidence_refs": refs(source.get("cause_evidence_refs", [])),
        "observations": observations,
        "hypotheses": hypotheses,
        **{
            key: [text(value) for value in items(source.get(key, []))]
            for key in ("missing_evidence", "next_checks", "limitations")
        },
        "termination_reason": text(termination_reason, 500),
    }
    if evidence_policy is not None and result["root_cause_service"]:
        policy_root = result["root_cause_service"]
        policy_fault = result["fault_type"]
        cause_refs = set(result["cause_evidence_refs"])
        if policy_root not in evidence_policy.allowed_services:
            issue("Root cause service was not in the initial or expanded candidate set")
            result["root_cause_service"] = ""
            result["fault_type"] = "unknown"
            result["outcome"] = "insufficient_evidence"
        else:
            matching_refs = set(
                evidence_policy.mechanism_refs.get((policy_root, policy_fault), frozenset())
            )
            reverse_only = any(
                edge[0] == policy_root
                and edge[1] != policy_root
                and any(key[0] == edge[1] for key in evidence_policy.observed_mechanism_refs)
                for ref in cause_refs
                if (edge := evidence_policy.topology_refs.get(ref)) is not None
            ) and not cause_refs.intersection(matching_refs)
            if reverse_only:
                issue(
                    "Caller cannot be established as root cause solely from a caller -> callee edge"
                )
                result["root_cause_service"] = ""
                result["fault_type"] = "unknown"
                result["outcome"] = "insufficient_evidence"
            elif policy_fault != "unknown":
                if policy_root in evidence_policy.ambiguous_services:
                    issue("Competing direct mechanisms are ambiguous; fault type must be unknown")
                    result["fault_type"] = "unknown"
                    result["outcome"] = "insufficient_evidence"
                elif policy_fault == "delay" and policy_root in evidence_policy.delay_blockers:
                    issue("Delay is a possible symptom while direct resource evidence remains")
                    result["fault_type"] = "unknown"
                    result["outcome"] = "insufficient_evidence"
                elif not cause_refs.intersection(matching_refs):
                    issue("Fault type lacks a matching same-service mechanism evidence reference")
                    result["fault_type"] = "unknown"
                    result["outcome"] = "insufficient_evidence"
            if result["root_cause_service"] and result["fault_type"] == "unknown":
                observed_service_refs = {
                    ref
                    for (service, _mechanism), refs_for_mechanism in (
                        evidence_policy.observed_mechanism_refs.items()
                    )
                    if service == policy_root
                    for ref in refs_for_mechanism
                }
                if (
                    policy_root not in evidence_policy.ambiguous_services
                    or not cause_refs.intersection(observed_service_refs)
                ):
                    issue(
                        "Unknown fault may retain a root service only for cited competing direct mechanisms"
                    )
                    result["root_cause_service"] = ""
                    result["outcome"] = "insufficient_evidence"
    if synthetic_used or any("synthetic_fixture" in reason for _, reason in available.values()):
        result["limitations"] = (
            ["来源：synthetic_fixture（合成实验数据，非真实业务验证）"] + result["limitations"]
        )[:32]
    if outcome == "diagnosed" and not supported_observation:
        issue("Diagnosis lacks a supported hypothesis citing usable observations")
    production_check = context == "production" and require_complete and not authority_outcome
    if production_check:
        validate_production_cause(result, table, observed, target_service, issue)
    typed_supported_cause = any(
        hypothesis["status"] == "supported"
        and hypothesis["service"] == result["root_cause_service"]
        and hypothesis["fault_type"] == result["fault_type"]
        and bool(observed.intersection(hypothesis["supporting_refs"]))
        for hypothesis in hypotheses
    )
    complete = bool(
        result["root_cause_service"]
        and result["fault_type"] != "unknown"
        and observed.intersection(result["cause_evidence_refs"])
        and supported_observation
        and (not require_complete or typed_supported_cause)
        and (
            not require_comparison
            or (
                len(comparisons) >= 2
                and all(c["description"].strip() for c in comparisons)
                and any(observed.intersection(c["supporting_refs"]) for c in comparisons)
            )
        )
    )
    result["diagnosis_complete"] = complete and not issues
    if require_complete and not result["diagnosis_complete"] and not authority_outcome:
        if outcome == "diagnosed":
            result["outcome"] = "insufficient_evidence"
        result["missing_evidence"] = (
            result["missing_evidence"]
            + ["根因服务、故障机理或有效因果证据尚未完整确认；请保留不确定性。"]
        )[:32]
        if result["termination_reason"] == "sufficient_evidence":
            result["termination_reason"] = "incomplete_diagnosis"
    if outcome == "diagnosed" and issues:
        result["outcome"] = "insufficient_evidence"
    if authority_outcome:
        result["outcome"] = authority_outcome
    if production_check and result["outcome"] == "insufficient_evidence":
        if outcome == "diagnosed" or issues or result["root_cause_service"]:
            downgrade_production_claim(result)
        elif not result["next_checks"]:
            result["next_checks"] = ["补查目标服务故障时间窗内的原始指标、日志及异常前基线。"]
    confidence = calibrate_result(
        result,
        observed_refs=observed,
        issues=issues,
        threshold=abstain_threshold,
    )
    result.update(
        confidence=confidence.score,
        confidence_band=confidence.band,
        confidence_calibration=CALIBRATION_VERSION,
        abstention_reason=confidence.reason if confidence.abstain else "",
    )
    if enforce_abstention and confidence.abstain and (
        result["outcome"] == "diagnosed" or result["root_cause_service"] or result["fault_type"] != "unknown"
    ):
        result["outcome"] = "insufficient_evidence"
        result["root_cause_service"] = ""
        result["fault_type"] = "unknown"
        result["diagnosis_complete"] = False
        result["missing_evidence"] = (
            result["missing_evidence"]
            + ["置信度校准未达到发布阈值，已安全弃答；请补充独立指标、日志或变更证据。"]
        )[:32]
        result["termination_reason"] = "confidence_abstention"
    result["diagnosis_complete"] = result["diagnosis_complete"] and result["outcome"] == "diagnosed"
    result["validation_issues"] = issues
    return DiagnosisResult.model_validate(result).model_dump()


def _markdown(value: str) -> str:
    value = html.escape(_redact(value), quote=True)
    value = re.sub(r"([\\`*_{}\[\]()#+.!|>~-])", r"\\\1", value)
    return " ".join(value.splitlines())


def render_result(result: dict) -> str:
    """Render only bounded contract fields as deterministic, inert Markdown."""
    report = DiagnosisResult.model_validate(result)
    labels = {
        "diagnosed": "诊断结论（待人工复核）",
        "insufficient_evidence": "证据不足",
        "budget_exhausted": "诊断预算耗尽",
        "dependency_failed": "诊断依赖失败",
        "no_active_alerts": "当前范围无活跃告警",
        "legacy_unverified": "历史报告，未进行结构化校验",
    }
    lines = [f"## {labels[report.outcome]}", "", _markdown(report.summary)]
    lines += [
        "",
        f"置信度校准：{report.confidence:.2f}（{report.confidence_band}，{_markdown(report.confidence_calibration)}）",
    ]
    if report.abstention_reason:
        lines += ["弃答原因：" + _markdown(report.abstention_reason)]
    if report.root_cause_service or report.fault_type != "unknown":
        lines += [
            "",
            "根因服务：" + _markdown(report.root_cause_service or "未知"),
            "故障类型：" + _markdown(report.fault_type),
            "诊断完整性："
            + ("字段与证据引用完整，机理待复核" if report.diagnosis_complete else "未完整确认"),
        ]
    if report.termination_reason:
        lines += ["", f"终止原因：{_markdown(report.termination_reason)}"]
    if report.observations:
        lines += ["", "### 观测事实"]
        for item in report.observations:
            references = ", ".join(_markdown(ref) for ref in item.evidence_refs)
            lines.append(
                f"- {_markdown(item.text)}"
                + (f" （证据：{references}）" if references else " （无有效证据引用）")
            )
    if report.hypotheses:
        lines += ["", "### 候选原因"]
        for item in report.hypotheses:
            typed_cause = (
                f" ({_markdown(item.service)}/{_markdown(item.fault_type)})"
                if item.service or item.fault_type != "unknown"
                else ""
            )
            lines.append(f"- {_markdown(item.description)}{typed_cause} [{item.status}]")
            if item.supporting_refs:
                lines.append(
                    "  - 支持：" + ", ".join(_markdown(ref) for ref in item.supporting_refs)
                )
            if item.opposing_refs:
                lines.append("  - 反证：" + ", ".join(_markdown(ref) for ref in item.opposing_refs))
    if report.candidate_comparisons:
        lines += ["", "### 候选服务与机理比较"]
        for item in report.candidate_comparisons:
            typed_cause = (
                f" ({_markdown(item.service)}/{_markdown(item.fault_type)})"
                if item.service or item.fault_type != "unknown"
                else ""
            )
            lines.append(f"- {_markdown(item.description)}{typed_cause} [{item.status}]")
            if item.supporting_refs:
                lines.append("  - 支持：" + ", ".join(_markdown(ref) for ref in item.supporting_refs))
            if item.opposing_refs:
                lines.append("  - 反证：" + ", ".join(_markdown(ref) for ref in item.opposing_refs))
    if report.affected_services:
        lines += ["", "受影响服务：" + ", ".join(_markdown(s) for s in report.affected_services)]
    for key, label in (
        ("missing_evidence", "缺失证据"),
        ("next_checks", "后续验证"),
        ("limitations", "范围与限制"),
        ("validation_issues", "引用校验问题"),
    ):
        values = getattr(report, key)
        if values:
            lines += ["", f"### {label}", *(f"- {_markdown(value)}" for value in values)]
    return "\n".join(lines).strip() + "\n"
