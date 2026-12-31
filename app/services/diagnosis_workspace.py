"""Visibility and bounded, read-only projections for the diagnosis workspace."""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import HTTPException, Request
from sqlalchemy import and_, false, func, or_, select

from app.config import config
from app.core.data_safety import redact_sensitive
from app.db.models import DiagnosisHandoffEvent, DiagnosisJob, DiagnosisReport
from app.repositories.diagnosis import (
    _SUMMARY_FIELDS,
    DiagnosisRepository,
    InMemoryDiagnosisRepository,
    SQLAlchemyDiagnosisRepository,
)
from app.services.organization import allowed_services

Period = Literal["", "all", "1h", "24h", "7d", "30d", "90d"]
Review = Literal["", "all", "pending", "following", "reviewed", "mine"]
Trigger = Literal["", "all", "manual", "alertmanager"]
AlertStatus = Literal["", "firing", "resolved", "not_applicable"]
_INTERVALS = {"1h": 120, "24h": 3600, "7d": 21600, "30d": 86400, "90d": 259200}
_STATUSES = {"queued", "running", "retrying", "completed", "failed", "interrupted", "dead_lettered"}
_RESULT_FIELDS = ("outcome", "summary", "root_cause_service", "fault_type", "diagnosis_complete")


Actor = tuple[str, bool, frozenset[str] | None]


def diagnosis_actor(request: Request) -> Actor:
    """Return persisted identity, legacy privilege, and optional service scope."""
    principal = getattr(request.state, "principal", None)
    if principal is not None:
        return f"user:{principal.user_id}", principal.role == "admin", allowed_services(request)
    if getattr(request.state, "auth_kind", None) == "api_key":
        return "api-key:" + hashlib.sha256(config.api_key.encode()).hexdigest(), True, None
    if not config.auth_enabled:
        return "local-development", True, None
    raise HTTPException(status_code=401, detail="Authentication required")


def _visible(trigger: str, creator: str | None, actor: Actor, service: str | None) -> bool:
    owner, legacy, scope = actor
    if scope is not None:
        # Manual scans can contain deployment-wide data, even if the final service is in scope.
        return trigger == "alertmanager" and service in scope
    return trigger != "manual" or creator == owner or (creator is None and legacy)


def require_job_access(request: Request, job: DiagnosisJob | dict[str, Any] | None) -> None:
    """Check raw repository data before returning a report, subscribing or collaborating."""
    actor = diagnosis_actor(request)
    if job is None:
        raise HTTPException(status_code=404, detail="Diagnosis job not found")
    if isinstance(job, DiagnosisJob):
        trigger, alert, service = job.trigger, job.alert_payload, job.service
    else:
        trigger, alert, service = job["trigger"], job.get("alert", {}), job.get("service")
    if not _visible(trigger, alert.get("owner"), actor, service):
        if actor[2] is not None:
            raise HTTPException(status_code=404, detail="Diagnosis job not found")
        raise HTTPException(status_code=403, detail="Diagnosis access is not permitted")


async def authorize_subscription(
    request: Request, repository: DiagnosisRepository, diagnosis_id: str
) -> None:
    """Reconnect without loading the whole event history just to check ownership."""
    if isinstance(repository, SQLAlchemyDiagnosisRepository):
        async with repository._sessions() as session:
            row = (
                await session.execute(
                    select(
                        DiagnosisJob.trigger,
                        DiagnosisJob.alert_payload["owner"].as_string(),
                        DiagnosisJob.service,
                    ).where(DiagnosisJob.diagnosis_id == diagnosis_id)
                )
            ).one_or_none()
        job = {"trigger": row[0], "alert": {"owner": row[1]}, "service": row[2]} if row else None
    else:
        job = await repository.get_job(diagnosis_id)
    require_job_access(request, job)


def _visibility_condition(actor: Actor):
    owner, legacy, scope = actor
    if scope is not None:
        return and_(DiagnosisJob.trigger == "alertmanager", DiagnosisJob.service.in_(scope))
    creator = DiagnosisJob.alert_payload["owner"].as_string()
    return or_(
        DiagnosisJob.trigger != "manual",
        creator == owner,
        creator.is_(None) if legacy else false(),
    )


def _with_latest_handoff(statement):
    # The composite PK supports an indexed lookup for each job. Selecting only the
    # latest version avoids duplicate rows and counts when a task changes hands.
    event = DiagnosisHandoffEvent
    latest = (
        select(event.version)
        .where(event.diagnosis_id == DiagnosisJob.diagnosis_id)
        .order_by(event.version.desc())
        .limit(1)
        .correlate(DiagnosisJob)
        .scalar_subquery()
    )
    return statement.outerjoin(
        event, and_(event.diagnosis_id == DiagnosisJob.diagnosis_id, event.version == latest)
    )


def _workspace_page():
    event = DiagnosisHandoffEvent
    result = DiagnosisReport.structured_result
    return _with_latest_handoff(
        select(
            *(getattr(DiagnosisJob, field) for field in _SUMMARY_FIELDS),
            *(result[field].as_string().label(field) for field in _RESULT_FIELDS[:-1]),
            result["diagnosis_complete"].as_boolean().label("diagnosis_complete"),
            event.assignee_id,
            event.assignee_name,
            func.coalesce(event.version, 0).label("handoff_version"),
            func.coalesce(event.status, "pending").label("handoff_status"),
        )
        .select_from(DiagnosisJob)
        .outerjoin(DiagnosisReport, DiagnosisReport.diagnosis_id == DiagnosisJob.diagnosis_id)
    )


def _summary(row):
    summary = dict(row)
    result = {field: summary.pop(field) for field in _RESULT_FIELDS}
    summary["diagnosis_result"] = result if result["outcome"] else None
    return summary


def _memory_rows(repository, actor, q, severity, trigger, since, review):
    # The in-memory test double has no handoff store. Read only summary keys under
    # its lock, without deep-copying every evidence transcript in the repository.
    if review not in ("", "all", "pending"):
        return
    for job in repository._jobs.values():
        if not _visible(
            job["trigger"], job.get("alert", {}).get("owner"), actor, job.get("service")
        ):
            continue
        if trigger and job["trigger"] != trigger:
            continue
        if severity and (job.get("severity") or "none").lower() != severity:
            continue
        if since and datetime.fromisoformat(job["created_at"]) < since:
            continue
        if q and not any(
            q.lower() in (job.get(field) or "").lower()
            for field in ("service", "alert_name", "diagnosis_id")
        ):
            continue
        result = job.get("diagnosis_result") or {}
        yield {
            **{field: job.get(field) for field in _SUMMARY_FIELDS},
            **{field: result.get(field) for field in _RESULT_FIELDS},
            "assignee_id": None,
            "assignee_name": None,
            "handoff_status": "pending",
            "handoff_version": 0,
        }


def _activity_window(
    period: Period, now: datetime, earliest: datetime | None
) -> tuple[datetime, int, int]:
    """Use a rolling window. For all time, size the buckets from visible records only."""
    if period in _INTERVALS:
        step = _INTERVALS[period]
        size = int(period[:-1]) * (86400 if period.endswith("d") else 3600) // step
    else:
        if earliest and earliest.tzinfo is None:
            earliest = earliest.replace(tzinfo=UTC)
        size = 30
        span = (now - (earliest or now)).total_seconds() / size
        unit = 86400 if span >= 86400 else 3600 if span >= 3600 else 60
        step = max(120, math.ceil(span / unit) * unit)
    return now - timedelta(seconds=step * size), step, size


def _activity_counts(
    window: tuple[datetime, int, int], records: Iterable[tuple[str, int, float]]
) -> tuple[dict[str, int], dict[str, Any]]:
    """Count by creation time and current status. Clamp clock skew at the edges."""
    start, step, size = window
    bins: list[Counter[str]] = [Counter() for _ in range(size)]
    counts: Counter[str] = Counter()
    for status, total, bucket in records:
        counts[status] += total
        bins[max(0, min(size - 1, int(bucket)))][status] += total
    return dict(counts), {
        "started_at": start.isoformat(),
        "interval_seconds": step,
        "bins": [dict(part) for part in bins],
    }


async def list_visible_jobs(
    request: Request,
    repository: DiagnosisRepository,
    *,
    limit: int,
    offset: int,
    q: str = "",
    status: str = "",
    severity: str = "",
    trigger: Trigger = "",
    period: Period = "",
    review: Review = "",
    alert_status: AlertStatus = "",
    activity: bool = False,
    legacy: bool = False,
) -> dict[str, Any]:
    """Apply access before pagination and before computing status facets."""
    actor = diagnosis_actor(request)
    q = q.strip()
    status = status.strip().lower()
    statuses = {s.strip() for s in status.split(",")} if status not in ("", "all") else set()
    if not statuses <= _STATUSES:
        raise HTTPException(status_code=422, detail="Invalid diagnosis status")
    severity = severity.strip().lower()
    if severity == "all":
        severity = ""
    if trigger == "all":
        trigger = ""
    now = datetime.now(UTC)
    since = _activity_window(period, now, None)[0] if period in _INTERVALS else None

    if isinstance(repository, InMemoryDiagnosisRepository):
        async with repository._lock:
            rows = list(_memory_rows(repository, actor, q, severity, trigger, since, review))
        if alert_status:
            rows = [row for row in rows if row["alert_status"] == alert_status]
        if activity:
            times = [datetime.fromisoformat(row["created_at"]) for row in rows]
            window = _activity_window(period, now, min(times, default=None))
            start, step, _ = window
            counts, series = _activity_counts(
                window,
                (
                    (row["status"], 1, (ts - start).total_seconds() // step)
                    for row, ts in zip(rows, times, strict=True)
                ),
            )
        else:
            counts = dict(Counter(row["status"] for row in rows))
        rows = [row for row in rows if not statuses or row["status"] in statuses]
        rows.sort(key=lambda row: (row["created_at"], row["diagnosis_id"]), reverse=True)
        page = rows[offset : offset + limit]
        if legacy:
            return {
                "jobs": redact_sensitive(
                    [{key: row[key] for key in _SUMMARY_FIELDS} for row in page]
                )
            }
    else:
        if not isinstance(repository, SQLAlchemyDiagnosisRepository):
            raise TypeError("Diagnosis workspace requires a queryable diagnosis repository")
        job = DiagnosisJob
        order = (job.created_at.desc(), job.diagnosis_id.desc())
        filters = [_visibility_condition(actor)]
        if q:
            filters.append(
                or_(
                    *(
                        col.icontains(q, autoescape=True)
                        for col in (job.service, job.alert_name, job.diagnosis_id)
                    )
                )
            )
        if severity:
            filters.append(func.lower(func.coalesce(job.severity, "none")) == severity)
        if trigger:
            filters.append(job.trigger == trigger)
        if alert_status:
            filters.append(job.alert_status == alert_status)
        if since:
            filters.append(job.created_at >= since)
        counts_query = select(job.status, func.count()).group_by(job.status)
        if review not in ("", "all"):
            counts_query = _with_latest_handoff(counts_query)
            if review == "mine":
                user_id = getattr(getattr(request.state, "principal", None), "user_id", None)
                filters.append(
                    DiagnosisHandoffEvent.assignee_id == user_id if user_id is not None else false()
                )
            else:
                filters.append(func.coalesce(DiagnosisHandoffEvent.status, "pending") == review)

        async with repository._sessions() as session:
            if legacy:
                query = select(*(getattr(job, key) for key in _SUMMARY_FIELDS))
                query = query.where(*filters).order_by(*order).limit(limit).offset(offset)
                return {
                    "jobs": redact_sensitive(
                        [dict(row) for row in (await session.execute(query)).mappings()]
                    )
                }
            # Keep facets and the requested page consistent while workers update jobs.
            if session.get_bind().dialect.name == "postgresql":
                await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            counts_query = counts_query.where(*filters)
            if activity:
                earliest = None
                if not since:
                    earliest = await session.scalar(
                        counts_query.with_only_columns(
                            func.min(job.created_at), maintain_column_froms=True
                        ).group_by(None)
                    )
                window = _activity_window(period, now, earliest)
                start, step, _ = window
                # Reuse the facet scan, not a second query per bucket or a paginated sample.
                seconds = func.extract("epoch", job.created_at)
                if session.get_bind().dialect.name == "sqlite":
                    seconds = (func.julianday(job.created_at) - 2440587.5) * 86400
                bucket = func.floor((seconds - start.timestamp()) / step).label("bucket")
                records = await session.execute(counts_query.add_columns(bucket).group_by("bucket"))
                counts, series = _activity_counts(window, records.tuples())
            else:
                counts = dict((await session.execute(counts_query)).all())
            if statuses:
                filters.append(job.status.in_(statuses))
            query = _workspace_page().where(*filters).order_by(*order).limit(limit).offset(offset)
            page = (await session.execute(query)).mappings().all()

    jobs = redact_sensitive([_summary(row) for row in page])
    for item in jobs:
        result = item["diagnosis_result"]
        if result and result["summary"]:
            result["summary"] = result["summary"][:240]
    return {
        "jobs": jobs,
        "total": sum(count for key, count in counts.items() if not statuses or key in statuses),
        "status_counts": counts,
        **({"activity": series} if activity else {}),
        "limit": limit,
        "offset": offset,
    }
