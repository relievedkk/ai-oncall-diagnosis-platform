"""Review a published diagnosis independently and freeze reproducible field cohorts."""

import json
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, func, select, tuple_
from sqlalchemy.dialects.postgresql import insert

from app.core.operation_trace import aware
from app.db.models import (
    DiagnosisJob as Job,
    FieldBatch,
    FieldDecision as Decision,
    FieldRun,
    IncidentReview as Review,
)
from app.evaluation import field
from app.services.business_sources import SOURCE_PATTERN
from app.services.diagnosis_workspace import _visibility_condition
from app.services.incident_reviews import TERMINAL, latest_version

MAX_ROSTER = 10000
SOURCES_RE = f"^{SOURCE_PATTERN}$"
DecisionReason = Literal[
    "accepted", "duplicate", "exercise", "incorrect_label", "sensitive", "invalid_source"
]
State = Literal["all", "unpublished", "pending", "accepted", "excluded"]
CONFLICT = "任务、复盘或样本已更新，请刷新后复核"


class Adjudication(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    attempt: int = Field(ge=0, le=2147483647)
    review_version: int = Field(ge=1, le=2147483647)
    version: int = Field(ge=0, lt=2147483647)
    reason: DecisionReason
    incident_key: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,79}$")

    @model_validator(mode="after")
    def validate_key(self):
        if (self.reason == "accepted") != (self.incident_key is not None):
            raise ValueError("A canonical ticket ID is required only on acceptance")
        if self.incident_key:
            self.incident_key = self.incident_key.upper()
            if not field.valid_label(self.incident_key):
                raise ValueError("Use an opaque incident identifier")
        return self


class FreezeBatch(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    source: str = Field(pattern=SOURCES_RE, max_length=64)
    service: str = Field(default="", max_length=255, pattern=r"^[^\x00]*$")
    days: int = Field(ge=1, le=180)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def _digest(value):
    return sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def trusted(job):
    source = job.ingest_source or ""
    return (
        job.trigger == "alertmanager"
        and job.ingest_environment in ("production", "staging")
        and re.fullmatch(SOURCES_RE, source) is not None
        and source.startswith(job.ingest_environment + "-")
        and re.fullmatch("[0-9a-f]{64}", job.ingest_revision or "") is not None
    )


def _origin():
    return and_(
        Job.trigger == "alertmanager",
        Job.ingest_source.is_not(None),
        Job.ingest_environment.in_(("production", "staging")),
        Job.ingest_revision.is_not(None),
    )


def _case_id(job_id):
    return sha256(("incident:" + job_id).encode()).hexdigest()[:32]


def _to_row(job, review):
    if (
        not trusted(job)
        or not review
        or not review.published
        or review.attempt != job.attempt_count
    ):
        raise HTTPException(409, CONFLICT)
    snap = review.snapshot or {}
    if (
        snap.get("attempt") != review.attempt
        or snap.get("status") != job.status
        or snap.get("service") != job.service
        or snap.get("trigger") != "alertmanager"
    ):
        raise HTTPException(409, "快照与当前诊断不一致，需重新发布复盘")
    if any(obs.get("state") == "demo" for obs in snap.get("observations", [])):
        raise HTTPException(422, "包含演示证据，不可纳入业务评测")
    duration = None
    if snap.get("completed") and snap.get("received"):
        ms = round((aware(snap["completed"]) - aware(snap["received"])).total_seconds() * 1000)
        if ms >= 0:
            duration = ms
    return {
        "case_id": _case_id(job.diagnosis_id),
        "service": job.service,
        "alert_name": snap.get("alert"),
        "severity": snap.get("severity"),
        "finding": review.content["finding"],
        "actual_service": review.content.get("service") or None,
        "actual_fault": review.content.get("fault_type") or None,
        "outcome": snap.get("outcome"),
        "predicted_service": snap.get("prediction") or None,
        "predicted_fault": snap.get("fault") or None,
        "complete": snap.get("complete") is True,
        "candidates": snap.get("candidates", []),
        "latency_ms": duration,
        "status": snap["status"],
        "evidence": snap.get("observations", []),
    }


def _decisions(job_id, version):
    return (
        select(Decision)
        .where(Decision.diagnosis_id == job_id, Decision.review_version == version)
        .order_by(Decision.version.desc())
    )


async def adjudication(session, job, user, command=None):
    if not trusted(job):
        raise HTTPException(404, "此任务没有可核验的独立来源")
    review = await session.scalar(
        select(Review)
        .where(Review.diagnosis_id == job.diagnosis_id, Review.attempt == job.attempt_count)
        .order_by(Review.version.desc())
        .limit(1)
    )
    if job.status not in TERMINAL or not review or not review.published:
        raise HTTPException(409, "请先发布当前轮次的最新复盘，草稿暂不纳入复核")
    previous = list(await session.scalars(_decisions(job.diagnosis_id, review.version).limit(20)))
    version = previous[0].version if previous else 0
    contributed = bool(
        user
        and await session.scalar(
            select(Review.version)
            .where(
                Review.diagnosis_id == job.diagnosis_id,
                Review.attempt == job.attempt_count,
                Review.actor_id == user.user_id,
            )
            .limit(1)
        )
    )
    blocker = None
    try:
        row = _to_row(job, review)
        field.build_dataset([row], environment=job.ingest_environment, batch_id="preview")
    except field.FieldError:
        blocker = "复盘标签或证据格式不合规，请使用短服务标识和机理标签并重新发布"
    except HTTPException as exc:
        blocker = exc.detail
    if command:
        if not user or contributed:
            raise HTTPException(403, "须由未参与本轮复盘编辑的另一位值班员或管理员复核")
        if (command.attempt, command.review_version, command.version) != (
            job.attempt_count,
            review.version,
            version,
        ):
            raise HTTPException(409, CONFLICT)
        if command.reason == "accepted" and blocker:
            raise HTTPException(422, blocker)
        if previous and (previous[0].reason, previous[0].incident_key) == (
            command.reason,
            command.incident_key,
        ):
            raise HTTPException(409, "与当前决定相同，无需重复提交")
        result = await session.execute(
            insert(Decision)
            .values(
                diagnosis_id=job.diagnosis_id,
                review_version=review.version,
                version=version + 1,
                attempt=job.attempt_count,
                reason=command.reason,
                incident_key=command.incident_key,
                actor_id=user.user_id,
                actor_name=user.display_name,
            )
            .on_conflict_do_nothing()
        )
        if result.rowcount != 1:
            raise HTTPException(409, CONFLICT)
        return {"version": version + 1, "reason": command.reason}
    return {
        "review_version": review.version,
        "attempt": review.attempt,
        "version": version,
        "source": job.ingest_source,
        "revision": job.ingest_revision,
        "service": job.service,
        "author": review.actor_name,
        "finding": review.content["finding"],
        "actual_service": review.content.get("service"),
        "actual_fault": review.content.get("fault_type"),
        "can_write": bool(user and not contributed),
        "contributed": contributed,
        "blocker": blocker,
        "evidence_counts": (review.snapshot or {}).get("evidence_counts", {}),
        "history": [
            {
                "reason": r.reason,
                "actor": r.actor_name,
                "at": r.created_at,
                "incident_key": r.incident_key,
                "version": r.version,
            }
            for r in previous
        ],
    }


def _state(row):
    if not row.published:
        return "unpublished"
    if not row.reason:
        return "pending"
    return "accepted" if row.reason == "accepted" else "excluded"


async def roster(session, actor, now, days, source, service, *, lock=False):
    visible = [
        _visibility_condition(actor),
        _origin(),
        Job.created_at <= now,
    ]
    filters = [*visible, Job.created_at >= now - timedelta(days=days)]
    origins = (
        await session.execute(
            select(Job.ingest_source, Job.ingest_environment, func.count())
            .where(*filters)
            .group_by(Job.ingest_source, Job.ingest_environment)
            .order_by(Job.ingest_environment, Job.ingest_source)
        )
    ).all()
    sources = [{"name": name, "environment": env, "jobs": count} for name, env, count in origins]
    if not source:
        source = sources[0]["name"] if sources else ""
    env = next((s["environment"] for s in sources if s["name"] == source), None)
    if source and not env:
        # A narrower time range must not silently select a different source.
        env = await session.scalar(
            select(Job.ingest_environment)
            .where(
                *visible, Job.ingest_source == source, Job.created_at >= now - timedelta(days=180)
            )
            .limit(1)
        )
        if not env:
            raise HTTPException(404, "当前范围没有该来源的业务任务")
        sources.append({"name": source, "environment": env, "jobs": 0})
    filters.extend([Job.ingest_source == source, Job.status.in_(TERMINAL)])
    if service:
        filters.append(Job.service == service)
    statement = (
        current_rows()
        .where(*filters)
        .order_by(Job.created_at.desc(), Job.diagnosis_id)
        .limit(MAX_ROSTER + 1)
    )
    if lock:
        statement = statement.with_for_update(of=Job, read=True, nowait=True)
    rows = (await session.execute(statement)).all()
    return _summarize(rows, source, service, days, env, sources)


def current_rows():
    """One row per job, always bound to the latest version of this attempt."""
    last = (
        select(Decision.version)
        .where(Decision.diagnosis_id == Job.diagnosis_id, Decision.review_version == Review.version)
        .order_by(Decision.version.desc())
        .limit(1)
        .correlate(Job, Review)
        .scalar_subquery()
    )
    return (
        select(
            Job.diagnosis_id,
            Job.service,
            Job.status,
            Job.attempt_count,
            Job.alert_name,
            Job.created_at,
            Job.ingest_source,
            Job.ingest_environment,
            Job.ingest_revision,
            Job.trigger,
            Job.event_key,
            Job.alert_payload["catalog_binding"].as_string().label("binding"),
            Review.version.label("review_version"),
            Review.published,
            Review.actor_id.label("author"),
            Review.content["finding"].as_string().label("finding"),
            Review.snapshot["evidence_counts"]["observed"].as_integer().label("observed"),
            Review.snapshot["evidence_counts"]["demo"].as_integer().label("demo"),
            Decision.version,
            Decision.attempt.label("decision_attempt"),
            Decision.actor_id.label("reviewer"),
            Decision.reason,
            Decision.incident_key,
        )
        .select_from(Job)
        .outerjoin(
            Review,
            and_(Review.diagnosis_id == Job.diagnosis_id, Review.version == latest_version()),
        )
        .outerjoin(
            Decision,
            and_(
                Decision.diagnosis_id == Job.diagnosis_id,
                Decision.review_version == Review.version,
                Decision.version == last,
            ),
        )
    )


def eligible(row):
    return bool(
        trusted(row)
        and row.published
        and row.reason == "accepted"
        and row.incident_key
        and row.author != row.reviewer
        and row.decision_attempt == row.attempt_count
        and not row.demo
        and row.status in TERMINAL
    )


def bound_receiver(row):
    return bool(
        re.fullmatch(r"source-[0-9a-f]{64}", row.event_key or "")
        and re.fullmatch(r"[0-9a-f]{64}", row.binding or "")
    )


def _summarize(rows, source, service, days, env, sources):
    truncated = len(rows) > MAX_ROSTER
    rows = rows[:MAX_ROSTER]
    counts = Counter(_state(r) for r in rows)
    approved = [r for r in rows if _state(r) == "accepted"]
    duplicates = {k for k, n in Counter(r.incident_key for r in approved).items() if n > 1}
    usable = [r for r in approved if eligible(r) and r.incident_key not in duplicates]
    confirmed = [r for r in usable if r.finding == "confirmed"]
    verified = [r for r in confirmed if r.ingest_environment == "production" and bound_receiver(r)]
    production = len(verified)
    observed = sum(bool(r.observed) for r in verified)
    keys = [
        [r.diagnosis_id, r.attempt_count, r.review_version, r.version, r.ingest_revision, r.status]
        for r in rows
    ]
    digest = _digest([source, service, days, keys])
    blocked = None
    if truncated or len(approved) > field.MAX_CASES:
        blocked = "超出冻结上限，请缩短窗口或筛选服务"
    elif not approved:
        blocked = "尚无经独立复核的可用样本"
    elif duplicates:
        blocked = "同一故障编号存在多个入选任务，请将重复项标记为重复告警"
    elif len(usable) != len(approved):
        blocked = "复核、轮次或来源存在不一致，请重新核验样本"
    return (
        {
            "source": source,
            "environment": env,
            "sources": sources,
            "service": service,
            "days": days,
            "counts": dict(counts, all=len(rows)),
            "readiness": {
                "minimum": field.MIN_CONFIRMED,
                "confirmed": len(confirmed),
                "production_confirmed": production,
                "production_observed": observed,
                "observations_needed": max(0, field.MIN_CONFIRMED - observed),
                "remaining": max(0, field.MIN_CONFIRMED - production),
                "complete_scan": not truncated,
                "duplicate_groups": len(duplicates),
                "duplicate_rows": sum(r.incident_key in duplicates for r in approved),
                "false_alarm": sum(r.finding == "false_alarm" for r in usable),
                "unknown": sum(r.finding == "unknown" for r in usable),
                "without_observations": sum(not r.observed for r in confirmed),
                "missing_binding": sum(not bound_receiver(r) for r in confirmed),
            },
            "truncated": truncated,
            "digest": digest,
            "blocked": blocked,
        },
        rows,
        approved,
        duplicates,
    )


async def queue(session, actor, now, days, source, service, state, offset, limit):
    info, rows, _, duplicates = await roster(session, actor, now, days, source, service)
    matches = [r for r in rows if state == "all" or _state(r) == state]
    info["items"] = [
        {
            "id": r.diagnosis_id,
            "alert": r.alert_name,
            "service": r.service,
            "at": r.created_at,
            "status": r.status,
            "state": _state(r),
            "version": r.review_version,
            "reason": r.reason,
            "attempt": r.attempt_count,
            "incident_key": r.incident_key,
            "duplicate": r.incident_key in duplicates,
        }
        for r in matches[offset : offset + limit]
    ]
    info["total"] = len(matches)
    return info


async def freeze(session, actor, user, command):
    info, _, approved, _ = await roster(
        session, actor, datetime.now(UTC), command.days, command.source, command.service, lock=True
    )
    if info["digest"] != command.digest:
        raise HTTPException(409, CONFLICT)
    if info["blocked"]:
        raise HTTPException(409, info["blocked"])
    selected = {j.diagnosis_id: j.review_version for j in approved}
    publications = {
        r.diagnosis_id: r
        for r in await session.scalars(
            select(Review).where(
                tuple_(Review.diagnosis_id, Review.version).in_(list(selected.items()))
            )
        )
    }
    rows = [_to_row(job, publications.get(job.diagnosis_id)) for job in approved]
    ident = uuid4().hex
    data = field.build_dataset(rows, environment=info["environment"], batch_id=ident)
    summary = data.pop("summary")
    # No original incident number or operator names are included in distributed files.
    manifest = {
        "counts": info["counts"],
        "days": command.days,
        "cases": {
            _case_id(j.diagnosis_id): {
                "id": j.diagnosis_id,
                "attempt": j.attempt_count,
                "review": j.review_version,
                "decision": j.version,
                "revision": j.ingest_revision,
            }
            for j in approved
        },
    }
    result = await session.execute(
        insert(FieldBatch)
        .values(
            id=ident,
            source=command.source,
            environment=info["environment"],
            service=command.service,
            digest=command.digest,
            actor_id=user.user_id,
            summary=summary,
            roster=manifest,
            files=data,
        )
        .on_conflict_do_nothing()
    )
    if result.rowcount != 1:
        ident = await session.scalar(
            select(FieldBatch.id).where(FieldBatch.digest == command.digest)
        )
    return {"id": ident, "created": result.rowcount == 1}


async def compare_release(session, batch, user, release, candidate):
    files = batch.files
    result = field.compare(files["questions"], files["answers"], files["baseline"], candidate)
    saved = await session.execute(
        insert(FieldRun)
        .values(
            batch_id=batch.id,
            release=release,
            actor_id=user.user_id,
            digest=result["candidate_digest"],
            result=result,
        )
        .on_conflict_do_nothing()
    )
    if saved.rowcount != 1:
        existing = await session.get(FieldRun, (batch.id, release))
        if not existing or existing.digest != result["candidate_digest"]:
            raise HTTPException(409, "此版本名称已用于其他结果，请使用新的版本号")
    return result
