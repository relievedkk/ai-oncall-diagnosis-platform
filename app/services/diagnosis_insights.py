"""Quality and capacity roll-ups over a visible, bounded diagnosis cohort."""

from __future__ import annotations

import math
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import and_, func, select
from sqlalchemy.orm import aliased

from app.config import config
from app.core.data_safety import redact_sensitive
from app.db.models import DiagnosisJob as Job, DiagnosisReport, IncidentReview as Review
from app.services.diagnosis_workspace import _visibility_condition, diagnosis_actor
from app.services.incident_reviews import TERMINAL, latest_version

MAX_COHORT = 20000


def _latency(seconds):
    data = sorted(t for t in seconds if t >= 0)
    if not data:
        return {"n": 0, "p50": None, "p95": None}
    return {
        "n": len(data),
        "p50": round(data[math.ceil(len(data) * 0.5) - 1], 2),
        "p95": round(data[math.ceil(len(data) * 0.95) - 1], 2),
    }


def _cost(counters):
    prices = (config.diagnosis_input_cny_per_million, config.diagnosis_output_cny_per_million)
    priced = all(value is not None for value in prices)
    observed = counters["metered_calls"]
    amount = None
    if priced and observed:
        total = sum(
            Decimal(str(rate)) * counters[key]
            for rate, key in zip(prices, ["input_tokens", "output_tokens"], strict=True)
        )
        amount = float(round(total / 1_000_000, 6))
    return {
        "priced": priced,
        "observed_cny": amount,
        "complete": bool(observed and observed == counters["model_calls"]),
        "rates": list(prices) if priced else None,
    }


def summarize(rows):
    quality = Counter(
        dict.fromkeys(
            (
                "terminal",
                "published",
                "unknown",
                "false_alarm",
                "confirmed",
                "issued",
                "wrong",
                "candidate_hit",
                "service_hit",
                "exact",
                "paired",
                "paired_hit",
                "baseline_hit",
                "missing",
                "failed",
                "observed",
                "demo",
                "retried",
                "model_calls",
                "model_input_bytes",
                "metered_calls",
                "input_tokens",
                "output_tokens",
            ),
            0,
        )
    )
    statuses, outcomes, arrivals, by_day, daily_errors = (Counter() for _ in range(5))
    delays = {"queue": [], "completion": [], "recovery": []}
    for row in rows:
        created = row["created_at"]
        minute = created.replace(second=0, microsecond=0)
        arrivals[minute] += 1
        day = created.date().isoformat()
        by_day[day] += 1
        statuses[row["status"]] += 1
        for name in (
            "model_calls",
            "model_input_bytes",
            "metered_calls",
            "input_tokens",
            "output_tokens",
        ):
            quality[name] += row[name] or 0
        quality["retried"] += row["attempt_count"] > 1
        terminal = row["status"] in TERMINAL
        for key, end in (
            ("queue", row["started_at"]),
            ("completion", row["completed_at"] if terminal else None),
            ("recovery", row["resolved_at"] if row["trigger"] == "alertmanager" else None),
        ):
            if end:
                delays[key].append((end - created).total_seconds())
        if not terminal:
            continue
        quality["terminal"] += 1
        if row["status"] != "completed":
            daily_errors[day] += 1
        outcomes[row["outcome"] or "unreported"] += 1
        score = row["score"]
        if not isinstance(score, dict):
            continue
        quality["published"] += 1
        finding = row["finding"]
        quality[finding] += 1
        for key in ("missing", "failed", "observed", "demo"):
            quality[key] += (row["counts"] or {}).get(key, 0)
        if finding == "unknown":
            continue
        for key in ("issued", "wrong", "candidate_hit", "service_hit", "exact"):
            quality[key] += int(bool(score.get(key)))
        if score.get("baseline_hit") is not None:
            quality["paired"] += 1
            quality["paired_hit"] += bool(score["service_hit"])
            quality["baseline_hit"] += bool(score["baseline_hit"])
    peak = max(arrivals.values(), default=0)
    return {
        "n": len(rows),
        "peak_per_minute": peak,
        "statuses": dict(statuses),
        "outcomes": dict(outcomes),
        "days": [
            {"day": day, "total": by_day[day], "errors": daily_errors[day]}
            for day in sorted(by_day)
        ],
        "latencies": {name: _latency(values) for name, values in delays.items()},
        "counts": dict(quality),
        "cost": _cost(quality),
        "budget": {
            "calls": config.diagnosis_max_model_calls,
            "bytes": config.diagnosis_max_model_input_bytes,
        },
    }


async def insights(session, request, days, service):
    cutoff = datetime.now(UTC) - timedelta(days=days)
    filters = [_visibility_condition(diagnosis_actor(request)), Job.created_at >= cutoff]
    if service:
        filters.append(Job.service == service)
    query = (
        select(
            Job.status,
            Job.trigger,
            Job.created_at,
            Job.started_at,
            Job.completed_at,
            Job.resolved_at,
            Job.model_calls,
            Job.attempt_count,
            Job.model_input_bytes,
            Job.metered_calls,
            Job.input_tokens,
            Job.output_tokens,
            DiagnosisReport.structured_result["outcome"].as_string().label("outcome"),
            Review.content["finding"].as_string().label("finding"),
            Review.snapshot["grade"].label("score"),
            Review.snapshot["evidence_counts"].label("counts"),
        )
        .select_from(Job)
        .outerjoin(DiagnosisReport, DiagnosisReport.diagnosis_id == Job.diagnosis_id)
        .outerjoin(
            Review,
            and_(
                Review.diagnosis_id == Job.diagnosis_id,
                Review.version == latest_version(published=True),
            ),
        )
        .where(*filters)
        .order_by(Job.created_at.desc(), Job.diagnosis_id.desc())
        .limit(MAX_COHORT + 1)
    )
    rows = (await session.execute(query)).mappings().all()
    return {
        **summarize(rows[:MAX_COHORT]),
        "truncated": len(rows) > MAX_COHORT,
        "since": cutoff,
        "service": redact_sensitive(service),
    }


async def review_list(session, request, days, service, state, limit, offset):
    filters = [
        _visibility_condition(diagnosis_actor(request)),
        Job.status.in_(TERMINAL),
        Job.created_at >= datetime.now(UTC) - timedelta(days=days),
    ]
    if service:
        filters.append(Job.service == service)
    if state in ("draft", "published"):
        filters.append(Review.published.is_(state == "published"))
    elif state == "pending":
        filters.append(Review.version.is_(None))
    publication = latest_version(published=True)
    if state == "scored":
        filters.append(publication.is_not(None))
    elif state == "unpublished":
        filters.append(publication.is_(None))
    elif state in ("wrong", "missed"):
        # Filter on the last published revision even if a newer draft exists.
        record = aliased(Review)
        key = "wrong" if state == "wrong" else "exact"
        filters.append(
            select(record.version)
            .where(
                record.diagnosis_id == Job.diagnosis_id,
                record.version == publication,
                record.snapshot["grade"][key].as_boolean().is_(state == "wrong"),
            )
            .correlate(Job)
            .exists()
        )
    join = and_(Review.diagnosis_id == Job.diagnosis_id, Review.version == latest_version())
    base = select(Job.diagnosis_id).outerjoin(Review, join).where(*filters)
    total = await session.scalar(select(func.count()).select_from(base.subquery()))
    stmt = (
        base.add_columns(
            Job.service,
            Job.alert_name,
            Job.status,
            Job.created_at,
            Job.trigger,
            Job.attempt_count,
            Review.version,
            Review.published,
            Review.actor_name,
            Review.created_at.label("updated_at"),
            Review.content["actions"].label("actions"),
            publication.label("published_version"),
        )
        .order_by(Job.created_at.desc(), Job.diagnosis_id.desc())
        .limit(limit)
        .offset(offset)
    )
    items = []
    for row in (await session.execute(stmt)).mappings():
        entry = dict(row)
        entry["open_actions"] = [
            action for action in entry.pop("actions") or [] if not action["done"]
        ]
        items.append(entry)
    return {"total": total, "items": redact_sensitive(items), "limit": limit, "offset": offset}
