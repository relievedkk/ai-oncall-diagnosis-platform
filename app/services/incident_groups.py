"""Group visible alert periods. Silencing is presentation-only, never a dispatch policy."""

from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import timedelta
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import case, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from app.core.data_safety import redact_sensitive
from app.core.operation_trace import aware
from app.db.models import AlertSilence as Silence, DiagnosisJob as Job
from app.services.diagnosis_workspace import _visibility_condition
from app.services.service_catalog import service_catalog

MAX_JOBS = 5000
MUTABLE = {"info", "warning"}


class SilenceDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=0, lt=2147483647)
    minutes: Literal[0, 15, 30, 60, 120]
    reason: str = Field(min_length=1, max_length=300)

    @field_validator("reason")
    @classmethod
    def clean(cls, value):
        if not value.strip() or not value.isprintable():
            raise ValueError("invalid reason")
        return redact_sensitive(value.strip())[:300]


def history(job):
    if job.trigger != "alertmanager" or not job.alert_name:
        raise HTTPException(422, "仅支持有规则名称的自动告警")
    return (
        select(Silence)
        .where(
            Silence.service == job.service,
            Silence.alert_name == job.alert_name,
            Silence.origin == (job.ingest_source or ""),
        )
        .order_by(Silence.version.desc())
    )


def decision(row, now):
    if row is None:
        return {"version": 0, "active": False}
    return {
        "version": row.version,
        "actor": row.actor_name,
        "reason": row.reason,
        "created_at": row.created_at,
        "expires_at": row.expires_at,
        "active": aware(row.expires_at) > now,
    }


async def silence(session, job, user, command, now):
    latest = await session.scalar(history(job).limit(1))
    current = decision(latest, now)
    conflict = HTTPException(409, "静默状态已变化，请刷新后复核")
    if current["version"] != command.version or (not command.minutes and not current["active"]):
        raise conflict
    if command.minutes and (
        job.alert_status != "firing" or (job.severity or "").lower() not in MUTABLE
    ):
        raise HTTPException(409, "仅未恢复的 warning 或 info 可申请静默")
    # The existing key spans origins. Allocate the next rule revision globally,
    # but check and display only this source's current decision.
    last = await session.scalar(
        select(func.max(Silence.version)).where(
            Silence.service == job.service, Silence.alert_name == job.alert_name
        )
    )
    result = await session.execute(
        insert(Silence)
        .values(
            service=job.service,
            alert_name=job.alert_name,
            origin=job.ingest_source or "",
            version=(last or 0) + 1,
            actor_id=str(user.user_id),
            actor_name=user.display_name,
            reason=command.reason,
            created_at=now,
            expires_at=now + timedelta(minutes=command.minutes),
        )
        .on_conflict_do_nothing()
    )
    if result.rowcount != 1:
        raise conflict
    return decision(await session.scalar(history(job).limit(1)), now)


def _priority(severity):
    return {"critical": 0, "warning": 2, "info": 3}.get(severity, 1)


def group_alerts(rows, now, minutes):
    buckets, groups = {}, []
    for row in sorted(rows, key=lambda r: (aware(r.created_at), r.diagnosis_id)):
        start = aware(row.created_at)
        resolved = row.alert_status == "resolved"
        origin = getattr(row, "ingest_source", None)
        rule = (origin, row.service, row.alert_name, resolved)
        group = buckets.get(rule)
        severity = (row.severity or "unknown").lower()
        if not group or (start - group["start"]).total_seconds() > minutes * 60:
            group = buckets[rule] = {
                "service": row.service,
                "source": origin,
                "rule": row.alert_name,
                "start": start,
                "resolved": resolved,
                "severity": severity,
                "jobs": [],
                "notifications": 0,
                "last": start,
                "silence": decision(row.silence, now),
            }
            groups.append(group)
        group["severity"] = min(group["severity"], severity, key=_priority)
        group["notifications"] += row.notification_count
        group["last"] = max(group["last"], aware(row.last_notified_at or start))
        group["jobs"].append(
            {
                "id": row.diagnosis_id,
                "severity": severity,
                "status": row.status,
                "created_at": start,
                "resolved_at": row.resolved_at,
                "notifications": row.notification_count,
                "instance": redact_sensitive(str(row.instance or ""))[:160],
            }
        )
    for group in groups:
        group["jobs"].sort(key=lambda j: _priority(j["severity"]))
        group["lead"] = group["jobs"][0]["id"]
        group["mutable"] = bool(
            group["rule"] and group["severity"] in MUTABLE and not group["resolved"]
        )
        group["view"] = (
            "resolved"
            if group["resolved"]
            else ("muted" if group["mutable"] and group["silence"]["active"] else "active")
        )
    return sorted(
        groups, key=lambda g: (g["resolved"], _priority(g["severity"]), -g["last"].timestamp())
    )


def correlate(page, groups, catalog, minutes):
    origins = {group.get("source") for group in page}
    for origin in origins:
        _correlate_source(
            [g for g in page if g.get("source") == origin],
            [g for g in groups if g.get("source") == origin],
            catalog,
            minutes,
        )


def _correlate_source(page, groups, catalog, minutes):
    # Only traverse services with a visible firing alert inside the same time window.
    by_service = defaultdict(list)
    reverse = defaultdict(set)
    for group in groups:
        if not group["resolved"]:
            by_service[group["service"]].append((group["start"], group["lead"]))
    for entries in by_service.values():
        entries.sort()
    for name in by_service:
        for dep in catalog.get(name, {}).get("depends_on", []):
            if dep in by_service:
                reverse[dep].add(name)
    for group in page:
        links = group["links"] = []
        if group["resolved"]:
            continue
        start = group["start"]
        visited = {group["service"]}
        for relation in ("dependency", "consumer"):
            queue = [[group["service"]]]
            for path in queue:
                node = path[-1]
                neighbors = (
                    sorted(reverse[node])
                    if relation == "consumer"
                    else catalog.get(node, {}).get("depends_on", [])
                )
                for name in neighbors:
                    if len(links) >= 8:
                        break
                    if name in visited or name not in by_service:
                        continue
                    candidates = by_service[name]
                    pos = bisect_left(candidates, (start,))
                    when, ident = min(
                        candidates[max(0, pos - 1) : pos + 1], key=lambda x: abs(x[0] - start)
                    )
                    delta = (when - start).total_seconds()
                    if abs(delta) > minutes * 60:
                        continue
                    visited.add(name)
                    links.append(
                        {
                            "relation": relation,
                            "path": path + [name],
                            "delta_seconds": round(delta),
                            "job": ident,
                        }
                    )
                    if len(path) < 3:
                        queue.append(path + [name])


async def incidents(session, actor, now, hours, window, view, query, offset, limit):
    latest = (
        select(Silence.version)
        .where(
            Silence.service == Job.service,
            Silence.alert_name == Job.alert_name,
            Silence.origin == func.coalesce(Job.ingest_source, ""),
        )
        .order_by(Silence.version.desc())
        .limit(1)
        .correlate(Job)
        .scalar_subquery()
    )
    active = Job.alert_status != "resolved"
    cutoff = now - timedelta(hours=hours)
    policy = aliased(Silence, name="silence")
    statement = (
        select(
            Job.diagnosis_id,
            Job.ingest_source,
            Job.created_at,
            Job.alert_status,
            Job.service,
            Job.alert_name,
            Job.severity,
            Job.notification_count,
            Job.status,
            Job.last_notified_at,
            Job.resolved_at,
            Job.alert_payload["labels"]["instance"].as_string().label("instance"),
            policy,
        )
        .outerjoin(
            policy,
            (policy.service == Job.service)
            & (policy.alert_name == Job.alert_name)
            & (policy.version == latest),
        )
        .where(
            _visibility_condition(actor),
            Job.trigger == "alertmanager",
            or_(active, Job.resolved_at >= cutoff, Job.created_at >= cutoff),
        )
        .order_by(
            active.desc(),
            case((func.lower(Job.severity) == "critical", 0), else_=1),
            Job.created_at.desc(),
            Job.diagnosis_id,
        )
        .limit(MAX_JOBS + 1)
    )
    rows = (await session.execute(statement)).all()
    groups = group_alerts(rows[:MAX_JOBS], now, window)
    search = query.strip().casefold()
    found = [
        g
        for g in groups
        if not search
        or search in (g["source"] or "").casefold()
        or search in g["service"].casefold()
        or search in (g["rule"] or "").casefold()
        or any(search in j["instance"].casefold() for j in g["jobs"])
    ]
    counts = Counter(g["view"] for g in found)
    matches = [g for g in found if view == "all" or g["view"] == view]
    page = matches[offset : offset + limit]
    correlate(page, groups, service_catalog.list_services(), window)
    return {
        "as_of": now,
        "truncated": len(rows) > MAX_JOBS,
        "scope_limit": MAX_JOBS,
        "counts": dict(counts, all=len(found)),
        "notifications": sum(g["notifications"] for g in found),
        "periods": sum(len(g["jobs"]) for g in found),
        "total": len(matches),
        "critical": sum(g["severity"] == "critical" and not g["resolved"] for g in found),
        "items": page,
    }
