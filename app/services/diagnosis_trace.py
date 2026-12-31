"""Project persisted workflow facts as spans, without parsing report prose or tool payloads."""

from sqlalchemy import select

from app.core.data_safety import redact_sensitive
from app.core.operation_trace import aware, span_id, trace_id
from app.db.models import DiagnosisEvidence, DiagnosisStep, OutboxEvent, RemediationAction
from app.services.diagnosis_insights import _cost, _latency


async def workflow_trace(session, job, include_actions):
    ident = job.diagnosis_id
    spans, models, clipped = [], [], []

    def record(key, kind, label, status, start, end=None, parent="ingest", **fields):
        duration = None if not end else round((aware(end) - aware(start)).total_seconds() * 1000)
        spans.append(
            {
                "id": span_id(ident, key),
                "parent": span_id(ident, parent) if parent else None,
                "kind": kind,
                "label": redact_sensitive(label)[:128],
                "status": status,
                "at": aware(start),
                "duration_ms": duration if duration is None or duration >= 0 else None,
                **fields,
            }
        )

    record(
        "ingest", "ingest", job.trigger, job.status, job.created_at, job.completed_at, parent=None
    )
    if job.resolved_at:
        record("resolved", "resolved", "Alertmanager", "resolved", job.resolved_at)

    async def events(model, columns, order):
        query = (
            select(*columns).where(model.diagnosis_id == ident).order_by(order, model.id).limit(251)
        )
        if model is OutboxEvent and not include_actions:
            query = query.where(model.event_type.startswith("diagnosis."))
        rows = (await session.execute(query)).all()
        if len(rows) > 250:
            clipped.append(model.__tablename__)
        return rows[:250]

    outbox = await events(
        OutboxEvent,
        [
            OutboxEvent.id,
            OutboxEvent.event_type,
            OutboxEvent.created_at,
            OutboxEvent.status,
            OutboxEvent.attempts,
            OutboxEvent.published_at,
        ],
        OutboxEvent.created_at,
    )
    for event in outbox:
        record(
            f"outbox:{event.id}",
            "publish",
            event.event_type,
            event.status,
            event.created_at,
            event.published_at,
            deliveries=event.attempts,
        )
    attempts = job.execution_history or []
    if not attempts and job.started_at:
        attempts = [
            {
                "attempt": job.attempt_count,
                "status": job.status,
                "started_at": job.started_at,
                "finished_at": job.completed_at,
                "legacy": True,
            }
        ]
    for execution in attempts:
        number = execution["attempt"]
        key = f"worker:{number}"
        # A retry and a redelivered original can overlap. Never infer lineage
        # from nearby wall-clock timestamps across hosts.
        parent = next(
            (
                f"outbox:{e.id}"
                for e in outbox
                if e.event_type.startswith("diagnosis.")
                and span_id(ident, f"outbox:{e.id}") == execution.get("parent")
            ),
            "ingest",
        )
        record(
            key,
            "execute",
            str(number),
            execution["status"],
            execution["started_at"],
            execution.get("finished_at"),
            parent,
            legacy=execution.get("legacy", False),
        )
        for index, model in enumerate(execution.get("models", [])):
            models.append(model)
            record(
                f"{key}:model:{index}",
                "model",
                model["model"],
                model["status"],
                model["started_at"],
                parent=key,
                duration_ms=model.get("duration_ms"),
                input_tokens=model.get("input_tokens"),
                output_tokens=model.get("output_tokens"),
            )
    step = DiagnosisStep
    steps = await events(
        step,
        [
            step.id,
            step.sequence,
            step.stage,
            step.status,
            step.started_at,
            step.completed_at,
            step.created_at,
        ],
        step.sequence,
    )
    for item in steps:
        record(
            f"step:{item.id}",
            "step",
            f"{item.sequence} · {item.stage}",
            item.status,
            item.started_at or item.created_at,
            item.completed_at,
        )
    ev = DiagnosisEvidence
    evidence = await events(
        ev, [ev.id, ev.step_id, ev.source, ev.evidence_type, ev.collected_at], ev.collected_at
    )
    keys = {s.id for s in steps}
    for item in evidence:
        record(
            f"evidence:{item.id}",
            "evidence",
            f"{item.source} · {item.evidence_type}",
            "observed",
            item.collected_at,
            parent=f"step:{item.step_id}" if item.step_id in keys else "ingest",
        )
    if include_actions:
        a = RemediationAction
        for action in await events(
            a,
            [a.id, a.action_type, a.status, a.created_at, a.completed_at, a.approved_at],
            a.created_at,
        ):
            record(
                f"action:{action.id}",
                "action",
                action.action_type,
                action.status,
                action.created_at,
                action.completed_at,
                action_id=action.id,
            )
            if action.approved_at:
                record(
                    f"approval:{action.id}",
                    "approval",
                    action.action_type,
                    "approved",
                    action.approved_at,
                    parent=f"action:{action.id}",
                    action_id=action.id,
                )
    usage = {
        key: getattr(job, key)
        for key in ("model_calls", "metered_calls", "input_tokens", "output_tokens")
    }
    return {
        "trace_id": trace_id(ident),
        "diagnosis_id": ident,
        "service": job.service,
        "rule": job.alert_name,
        "status": job.status,
        "clipped": clipped,
        "attempt_count": job.attempt_count,
        "models": {
            "observed": len(models),
            "errors": sum(m["status"] in {"error", "rate_limited"} for m in models),
            "latency_ms": _latency(
                [m["duration_ms"] for m in models if m.get("duration_ms") is not None]
            ),
            **usage,
            "cost": _cost(usage),
        },
        "spans": sorted(spans, key=lambda item: item["at"]),
    }
