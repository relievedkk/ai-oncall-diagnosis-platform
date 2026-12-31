"""Stable trace identity across API, transactional outbox, Celery and worker."""

import re
from contextvars import ContextVar
from datetime import UTC, datetime
from hashlib import sha256

delivery_parent = ContextVar("diagnosis_delivery_parent", default=None)


def verified_parent(diagnosis_id, headers):
    """Accept only a W3C parent from the job's own namespace."""
    value = headers.get("traceparent") if isinstance(headers, dict) else None
    if isinstance(value, str) and re.fullmatch(
        f"00-{trace_id(diagnosis_id)}-[0-9a-f]{{16}}-01", value
    ):
        return value[36:52]
    return None


def trace_id(diagnosis_id: str) -> str:
    return sha256(f"oncall:diagnosis:{diagnosis_id}".encode()).hexdigest()[:32]


def span_id(diagnosis_id: str, stage: str) -> str:
    return sha256(f"{trace_id(diagnosis_id)}:{stage}".encode()).hexdigest()[:16]


def traceparent(diagnosis_id: str, stage: str) -> str:
    return f"00-{trace_id(diagnosis_id)}-{span_id(diagnosis_id, stage)}-01"


def finish_attempt(history, status, now, usage=None):
    if not history or history[-1]["status"] != "running":
        return history
    current = dict(history[-1], status=status, finished_at=now.isoformat())
    if usage is not None:
        current["models"] = getattr(usage, "model_spans", [])[:100]
    return [*history[:-1], current]


def start_attempt(history, attempt, now):
    previous = finish_attempt(history, "lease_lost", now) or []
    return [
        *previous[-49:],
        {
            "attempt": attempt,
            "status": "running",
            "started_at": now.isoformat(),
            "parent": delivery_parent.get(),
        },
    ]


def aware(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value
