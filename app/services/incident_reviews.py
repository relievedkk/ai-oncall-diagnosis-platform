"""Versioned human ground truth and a bounded replay of recorded diagnosis facts."""

from __future__ import annotations

import math
import unicodedata
from datetime import UTC, date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.data_safety import redact_sensitive
from app.core.evidence import decode_evidence_result, successful_observation
from app.db.models import DiagnosisEvidence, DiagnosisJob, DiagnosisReport, IncidentReview

TERMINAL = ("completed", "failed", "interrupted", "dead_lettered")
MAX_EVIDENCE = 64
UNKNOWN = {"", "unknown", "n/a", "未知", "不确定", "未确定", "manual", "none", "null", "-"}


class ReviewText(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    @field_validator("*", mode="before")
    @classmethod
    def clean(cls, value):
        if isinstance(value, str):
            if len(value) > 4000 or any(
                unicodedata.category(c) in {"Cc", "Cs"} and c not in "\r\n\t" for c in value
            ):
                raise ValueError("Invalid text")
            return redact_sensitive(value.strip())
        return value


class FollowUp(ReviewText):
    task: str = Field(min_length=1, max_length=300)
    owner: str = Field(min_length=1, max_length=100)
    due: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    done: bool = False

    @field_validator("due")
    @classmethod
    def calendar_date(cls, value):
        date.fromisoformat(value)
        return value


class ReviewBody(ReviewText):
    finding: Literal["confirmed", "unknown", "false_alarm"] = "unknown"
    service: str = Field(default="", max_length=255)
    fault_type: str = Field(default="", max_length=160)
    impact: str = Field(default="", max_length=2000)
    cause: str = Field(default="", max_length=4000)
    resolution: str = Field(default="", max_length=2000)
    actions: list[FollowUp] = Field(default_factory=list, max_length=20)


class ReviewCommand(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    version: int = Field(ge=0, lt=2_147_483_647)
    attempt: int = Field(ge=0, le=2_147_483_647)
    publish: bool
    content: ReviewBody

    @model_validator(mode="after")
    def check_publication(self):
        body = self.content
        if not any(
            (body.impact, body.cause, body.resolution, body.service, body.fault_type, body.actions)
        ):
            raise ValueError("Empty review")
        if self.publish:
            if not all((body.impact, body.cause, body.resolution)):
                raise ValueError("Incomplete review")
            if body.finding == "confirmed" and not (
                _known(body.service) and _known(body.fault_type)
            ):
                raise ValueError("Incomplete ground truth")
        return self


def _known(value):
    return isinstance(value, str) and value.strip().casefold() not in UNKNOWN


def _text(value, limit=255):
    return redact_sensitive(value.strip())[:limit] if isinstance(value, str) else ""


def _instant(value):
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, UTC).isoformat()
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return when.astimezone(UTC).isoformat() if when.tzinfo else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def observation(row):
    """Never freeze arbitrary log records, raw prompts, queries or response bodies."""
    item = row.payload if isinstance(row.payload, dict) else {}
    result = decode_evidence_result(item) or {}
    kind = row.evidence_type
    if result.get("is_demo") or result.get("demo"):
        status = "demo"
    elif result.get("data_status") in ("no_data", "no_traffic"):
        status = "missing"
    elif (
        item.get("success") is False
        or result.get("data_status") == "query_failed"
        or any(result.get(key) for key in ("error", "Error", "isError"))
    ):
        status = "failed"
    elif successful_observation(kind, result):
        status = "observed"
    else:
        status = "missing"
    query = item.get("query") if isinstance(item.get("query"), dict) else {}
    points = result.get("data_points") if status == "observed" and kind == "metric" else []
    values = [float(point["value"]) for point in points]
    metric = query.get("metric_name") or query.get("metric")
    metric_names = ("up", "request_rate", "latency_p95", "error_rate", "cpu", "memory")
    return {
        "metric": metric if kind == "metric" and metric in metric_names else None,
        "source": _text(row.source, 128),
        "kind": kind,
        "state": status,
        "at": row.collected_at.isoformat(),
        "ref": _text(item.get("evidence_ref"), 160),
        "service": _text(query.get("service_name") or query.get("service")),
        "instance": _text(query.get("instance")),
        "start": _instant(query.get("start_time") or query.get("start")),
        "end": _instant(query.get("end_time") or query.get("end")),
        "range": [min(values), max(values)] if values and all(map(math.isfinite, values)) else None,
    }


def freeze(job, result, rows):
    result = result if isinstance(result, dict) else {}
    payload = job.alert_payload if isinstance(job.alert_payload, dict) else {}
    labels = payload.get("labels") if isinstance(payload.get("labels"), dict) else {}
    hypotheses = result.get("candidate_comparisons") or result.get("hypotheses") or []
    candidates = []
    if isinstance(hypotheses, list):
        for item in hypotheses[:16]:
            if (
                isinstance(item, dict)
                and item.get("status") != "rejected"
                and _known(item.get("service"))
            ):
                candidates.append(_text(item["service"]))
    return {
        "schema": 1,
        "severity": _text(getattr(job, "severity", None), 64),
        "status": job.status,
        "attempt": job.attempt_count,
        "service": _text(job.service),
        "instance": _text(labels.get("instance")),
        "alert": _text(job.alert_name),
        "trigger": job.trigger,
        "started": _instant(payload.get("startsAt") or payload.get("starts_at")),
        "received": job.created_at.isoformat(),
        "resolved": job.resolved_at.isoformat() if job.resolved_at else None,
        "completed": job.completed_at.isoformat() if job.completed_at else None,
        "outcome": _text(result.get("outcome"), 48),
        "prediction": _text(result.get("root_cause_service")),
        "fault": _text(result.get("fault_type"), 160),
        "candidates": list(dict.fromkeys(candidates)),
        "complete": result.get("diagnosis_complete") is True,
        "observations": [observation(row) for row in rows[:MAX_EVIDENCE]],
        "truncated": len(rows) > MAX_EVIDENCE,
    }


def grade(snapshot, truth):
    """Classify historical output. The deterministic baseline only sees the alert service."""

    def norm(value):
        return (value or "").strip().casefold()

    auto = snapshot["trigger"] == "alertmanager" and _known(snapshot["service"])
    baseline = snapshot["service"] if auto else None
    confirmed = truth["finding"] == "confirmed"
    actual = norm(truth.get("service")) if confirmed else None
    predicted = norm(snapshot["prediction"])
    diagnosed = snapshot["status"] == "completed" and snapshot["outcome"] == "diagnosed"
    # A legacy report may have named a service without meeting the evidence contract.
    issued = diagnosed and snapshot["complete"] and _known(predicted) and _known(snapshot["fault"])
    service_hit = bool(issued and actual == predicted) if confirmed else None
    candidate_hit = None
    exact = None
    if confirmed:
        candidate_hit = snapshot["status"] == "completed" and actual in {
            norm(item) for item in [*snapshot["candidates"], snapshot["prediction"]]
        }
        exact = bool(service_hit and norm(snapshot["fault"]) == norm(truth["fault_type"]))
    return {
        "baseline": baseline,
        "baseline_hit": actual == norm(baseline) if confirmed and auto else None,
        "candidate_hit": candidate_hit,
        "service_hit": service_hit,
        "exact": exact,
        "issued": issued,
        "wrong": issued and (exact is False or truth["finding"] == "false_alarm")
        if truth["finding"] != "unknown"
        else None,
    }


async def capture(session, job):
    report = await session.get(DiagnosisReport, job.diagnosis_id)
    event = DiagnosisEvidence
    # The worker clears the last structured report at claim time. Evidence is
    # append-only, so filter by the fenced attempt before applying the row cap.
    current = event.attempt == job.attempt_count
    if job.attempt_count <= 1:
        current = current | event.attempt.is_(None)
    rows = list(
        await session.scalars(
            select(event)
            .where(
                event.diagnosis_id == job.diagnosis_id,
                current,
                event.evidence_type.in_(("alert", "metric", "log")),
            )
            .order_by(event.id)
            .limit(MAX_EVIDENCE + 1)
        )
    )
    return freeze(job, report.structured_result if report else {}, rows)


def review_history(job_id):
    return (
        select(IncidentReview)
        .where(IncidentReview.diagnosis_id == job_id)
        .order_by(IncidentReview.version.desc())
    )


class ReviewConflict(Exception):
    pass


async def append_revision(session, job, user, command):
    if job.status not in TERMINAL or command.attempt != job.attempt_count:
        raise ReviewConflict
    latest = await session.scalar(review_history(job.diagnosis_id).limit(1))
    if command.version != (latest.version if latest else 0):
        raise ReviewConflict
    snapshot = await capture(session, job) if command.publish else None
    body = command.content.model_dump()
    if command.publish and body["finding"] != "confirmed":
        body.update(service="", fault_type="")
    if snapshot is not None:
        snapshot["grade"] = grade(snapshot, body)
        snapshot["evidence_counts"] = {
            key: sum(item["state"] == key for item in snapshot["observations"])
            for key in ("missing", "failed", "observed", "demo")
        }
    statement = (
        insert(IncidentReview)
        .values(
            diagnosis_id=job.diagnosis_id,
            version=command.version + 1,
            attempt=job.attempt_count,
            actor_id=user.user_id,
            actor_name=user.display_name,
            published=command.publish,
            content=body,
            snapshot=snapshot,
        )
        .on_conflict_do_nothing(
            index_elements=[IncidentReview.diagnosis_id, IncidentReview.version]
        )
        .returning(IncidentReview.version)
    )
    if await session.scalar(statement) is None:
        raise ReviewConflict


def latest_version(*, published=False):
    table = IncidentReview
    query = select(table.version).where(
        table.diagnosis_id == DiagnosisJob.diagnosis_id,
        table.attempt == DiagnosisJob.attempt_count,
    )
    if published:
        query = query.where(table.published.is_(True))
    return query.order_by(table.version.desc()).limit(1).correlate(DiagnosisJob).scalar_subquery()
