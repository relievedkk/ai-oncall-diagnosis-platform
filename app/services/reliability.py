"""Service-level objectives for automatic diagnosis and catalog-bound HTTP counters."""

import asyncio
import json
from collections import Counter, defaultdict
from datetime import timedelta

import httpx
from sqlalchemy import select

from app.config import config
from app.core.http_sli import (
    MAX_ROWS as MAX_HTTP_ROWS,
    availability_query,
    budget,
    parse_availability,
)
from app.core.operation_trace import aware
from app.db.models import DiagnosisJob as Job
from app.services.catalog_schema import SLO
from app.services.diagnosis_insights import _cost, _latency
from app.services.diagnosis_workspace import _visibility_condition
from app.services.observability import _slots
from app.services.service_catalog import service_catalog

MAX_ROWS = 20000


def evaluate(name, rows, policy, now, partial=False):
    profile = SLO.model_validate(policy)
    bad = pending = 0
    counters = Counter()
    durations, failures = [], []
    for row in rows:
        counters.update(
            {
                key: getattr(row, key)
                for key in ("model_calls", "metered_calls", "input_tokens", "output_tokens")
            }
        )
        started = aware(row.created_at)
        if row.status == "completed" and row.completed_at:
            elapsed = (aware(row.completed_at) - started).total_seconds()
            if elapsed >= 0:
                durations.append(elapsed)
                if elapsed <= profile.deadline_seconds:
                    continue
        elif (
            row.status in {"queued", "running", "retrying", "interrupted"}
            and (now - started).total_seconds() <= profile.deadline_seconds
        ):
            pending += 1
            continue
        bad += 1
        if len(failures) < 10:
            failures.append(
                {
                    "id": row.diagnosis_id,
                    "rule": row.alert_name,
                    "status": row.status,
                    "created_at": started,
                }
            )
    total = len(rows) - pending
    metrics = budget(total, bad, profile.target_percent, profile.minimum_samples)
    if partial:
        metrics = {"state": "partial", "actual": None, "remaining": None, "burn": None}
    return {
        "service": name,
        "total": total,
        "bad": bad,
        "pending": pending,
        "target": profile.target_percent,
        "deadline": profile.deadline_seconds,
        "minimum": profile.minimum_samples,
        "availability": profile.availability is not None,
        "latency": _latency(durations),
        "usage": dict(counters),
        "cost": _cost(counters),
        "failures": failures,
        "latest": rows[0].diagnosis_id if rows else None,
        **metrics,
    }


async def service_objectives(session, actor, now, days, service=""):
    statement = (
        select(
            Job.diagnosis_id,
            Job.service,
            Job.status,
            Job.created_at,
            Job.completed_at,
            Job.alert_name,
            Job.model_calls,
            Job.metered_calls,
            Job.input_tokens,
            Job.output_tokens,
        )
        .where(
            _visibility_condition(actor),
            Job.trigger == "alertmanager",
            (Job.ingest_environment.is_(None) | (Job.ingest_environment == "production")),
            Job.created_at >= now - timedelta(days=days),
            Job.created_at <= now,
        )
        .order_by(Job.created_at.desc(), Job.diagnosis_id)
        .limit(MAX_ROWS + 1)
    )
    if service:
        statement = statement.where(Job.service == service)
    rows = (await session.execute(statement)).all()
    catalog = service_catalog.list_services()
    grouped = defaultdict(list)
    for name in catalog:
        if (not service or service == name) and (actor[2] is None or name in actor[2]):
            grouped[name] = []
    for row in rows[:MAX_ROWS]:
        grouped[row.service].append(row)
    partial = len(rows) > MAX_ROWS
    items = [
        evaluate(name, entries, catalog.get(name, {}).get("slo", {}), now, partial)
        for name, entries in grouped.items()
    ]
    priority = {"exhausted": 0, "insufficient": 1, "ok": 2, "no_data": 3, "partial": 4}
    items.sort(key=lambda item: (priority[item["state"]], -item["bad"], item["service"]))
    return {"days": days, "as_of": now, "truncated": partial, "limit": MAX_ROWS, "items": items}


async def availability(name, entry, days):
    policy = SLO.model_validate(entry["slo"]).availability
    job = entry.get("prometheus_job") or name
    timeout = min(6.0, max(0.25, config.prometheus_request_timeout))
    try:
        query = availability_query(job, policy, days)
        async with (
            asyncio.timeout(timeout),
            _slots,
            httpx.AsyncClient(
                base_url=config.prometheus_base_url.rstrip("/"),
                trust_env=False,
                timeout=timeout,
                follow_redirects=False,
                headers={"Accept-Encoding": "identity"},
            ) as client,
            client.stream(
                "GET",
                "/api/v1/query",
                params={
                    "query": query,
                    "limit": MAX_HTTP_ROWS + 1,
                    "timeout": f"{int(timeout * 1000)}ms",
                },
            ) as response,
        ):
            response.raise_for_status()
            if response.headers.get("content-encoding", "identity") != "identity":
                raise ValueError
            data = bytearray()
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > 262144:
                    raise ValueError
                data.extend(chunk)
        return parse_availability(json.loads(data), policy)
    except (
        TimeoutError,
        httpx.HTTPError,
        httpx.InvalidURL,
        AttributeError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        OverflowError,
        RecursionError,
    ):
        return {"state": "unavailable"}
