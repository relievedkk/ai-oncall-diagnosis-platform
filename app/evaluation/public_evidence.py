"""Observable evidence envelopes for the public incident benchmark.

The public catalog contains postmortem summaries rather than raw production
telemetry.  This module makes that boundary explicit.  It emits only fields
that are visible in the pinned question and marks unavailable evidence instead
of manufacturing logs, metrics, changes, or dependency health.
"""

from __future__ import annotations

from hashlib import sha256
import json


EVIDENCE_VERSION = "public-observed-evidence-v1"


def _digest(value) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(raw.encode("utf8")).hexdigest()


def build_public_evidence(case: dict) -> dict:
    """Build a label-free evidence envelope from one public question.

    The function intentionally never reads ``component``, ``mechanism`` or
    ``cause``.  Its output is suitable for a blind model prompt and is useful
    for displaying what a public report can and cannot prove.
    """
    surfaces = list(case.get("surfaces", []))
    signals = list(case.get("signals", []))
    symptom = str(case.get("symptom", ""))
    metrics = [
        {"name": "affected_surface_count", "value": len(surfaces), "unit": "count", "status": "observed"},
        {"name": "signal_count", "value": len(signals), "unit": "count", "status": "observed"},
        {"name": "user_impact", "value": symptom, "unit": "report_text", "status": "reported"},
    ]
    logs = [
        {
            "source": "public_postmortem",
            "message": symptom,
            "status": "reported",
        }
    ]
    changes = [
        {
            "status": "unavailable",
            "reason": "固定公开复盘没有部署事件、配置变更或发布时间线",
        }
    ]
    dependencies = [
        {"name": surface, "status": "affected_surface", "evidence": "public_postmortem"}
        for surface in surfaces
    ]
    envelope = {
        "version": EVIDENCE_VERSION,
        "provenance": {
            "source": "pinned_public_incident_summary",
            "production_eligible": False,
            "case_digest": _digest({"surfaces": surfaces, "signals": signals, "symptom": symptom}),
        },
        "metrics": metrics,
        "logs": logs,
        "changes": changes,
        "dependencies": dependencies,
        "source_adapters": [
            {
                "name": "github_availability_reports",
                "kind": "public_postmortem",
                "case_bound": True,
                "status": "observed",
            },
            {
                "name": "google_status_nab_loghub",
                "kind": "public_metric_log_incident_corpus",
                "case_bound": False,
                "status": "available_for_replay",
                "command": "python -m app.evaluation.public_signals run --frozen-history",
            },
            {
                "name": "zenodo_http_replay",
                "kind": "public_http_log_corpus",
                "case_bound": False,
                "status": "available_for_replay",
            },
        ],
        "missing": [
            "time_series_metrics",
            "raw_application_logs",
            "deployment_and_config_changes",
            "dependency_health_and_trace_edges",
        ],
        "quality": {
            "independent_types": 1,
            "score": 0.25,
            "sufficient_for_production_diagnosis": False,
            "reason": "公开复盘摘要和用户影响描述来自同一公开来源，不能证明部署因果链",
        },
    }
    return envelope


def evidence_prompt(case: dict) -> str:
    """Return a compact, deterministic JSON block for a model system prompt."""
    return json.dumps(build_public_evidence(case), ensure_ascii=False, separators=(",", ":"))
