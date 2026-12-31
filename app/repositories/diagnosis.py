"""Diagnosis persistence, execution leases, and transactional outbox."""

from __future__ import annotations

import asyncio
import copy
import json
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from itertools import islice
from typing import Any, Literal, Protocol
from uuid import uuid4

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import load_only, selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.config import config
from app.core.data_safety import redact_sensitive
from app.core.operation_trace import finish_attempt, start_attempt
from app.db.models import (
    DiagnosisEvidence,
    DiagnosisJob,
    DiagnosisReport,
    DiagnosisStep,
    OutboxEvent,
)
from app.db.session import database_manager
from app.models.alerts import AlertmanagerAlert, alert_event_key, canonical_alert_timestamp
from app.repositories import pending_resolution as pending

ClaimResult = Literal["claimed", "completed", "busy", "missing", "dead_lettered"]
DIAGNOSIS_TASK_NAME = "app.tasks.diagnosis.run_diagnosis"
DEAD_LETTER_TASK_NAME = "app.tasks.diagnosis.dead_letter"
_TERMINAL_STATES = {"completed", "failed", "interrupted", "dead_lettered"}
_SUMMARY_FIELDS = (
    "diagnosis_id", "trigger", "status", "alert_status", "service", "alert_name",
    "ingest_source", "ingest_environment", "ingest_revision",
    "severity", "attempt_count", "model_calls", "model_input_bytes", "created_at",
    "updated_at", "started_at", "completed_at", "resolved_at", "dead_lettered_at",
)


def _validate_page(limit: int, offset: int = 0) -> None:
    if not 1 <= limit <= 100 or not 0 <= offset <= 100_000:
        raise ValueError("pagination outside supported bounds")


def _summary(job: Any) -> dict[str, Any]:
    getter = job.get if isinstance(job, dict) else lambda name: getattr(job, name, None)
    return {key: (_iso(value) if isinstance(value, datetime) else value)
            for key in _SUMMARY_FIELDS for value in [getter(key)]}


def _same_alert_period(job: dict[str, Any], values: dict[str, Any]) -> bool:
    if job.get("ingest_source") or values.get("ingest_source"):
        # Scoped jobs have canonical, source-bound event keys from day one.
        return False
    if job.get("trigger") != "alertmanager" or values.get("trigger") != "alertmanager":
        return False
    payload = values.get("alert", {})
    try:
        alert = AlertmanagerAlert.model_validate(payload)
        return _matches_alert(job, alert)
    except (ValueError, TypeError):
        return False


def _resolution_key(alert: AlertmanagerAlert, source: str | None, event_key: str | None) -> str:
    if alert.status != "resolved" or not alert.ends_at:
        raise ValueError("Expected a recovery time")
    if not source:
        return alert_event_key(alert)
    if not event_key:
        raise ValueError("Expected a source-bound period key")
    return event_key


async def _find_period(session, key, source, alert: AlertmanagerAlert | None) -> str | None:
    """Prefer the unique canonical key. Inspect labels only for historical spellings."""
    period = await session.scalar(
        select(DiagnosisJob.diagnosis_id).where(
            DiagnosisJob.event_key == key,
            DiagnosisJob.ingest_source == source,
            DiagnosisJob.trigger == "alertmanager",
        )
    )
    if period is not None or source or alert is None:
        return period
    statement = (
        select(DiagnosisJob)
        .where(DiagnosisJob.trigger == "alertmanager", DiagnosisJob.ingest_source.is_(None))
        .options(
            load_only(
                DiagnosisJob.diagnosis_id, DiagnosisJob.fingerprint, DiagnosisJob.alert_payload
            )
        )
    )
    if alert.fingerprint:
        statement = statement.where(DiagnosisJob.fingerprint == alert.fingerprint)
    else:
        statement = statement.where(
            or_(DiagnosisJob.fingerprint.is_(None), DiagnosisJob.fingerprint == "")
        )
        for field, value in alert.labels.items():
            statement = statement.where(
                DiagnosisJob.alert_payload["labels"][field].as_string() == value
            )
    candidates = await session.stream_scalars(statement.execution_options(yield_per=100))
    try:
        async for candidate in candidates:
            if _matches_alert(_job_identity(candidate), alert):
                return candidate.diagnosis_id
    finally:
        await candidates.close()
    return None


class DiagnosisLeaseLostError(RuntimeError):
    """The caller no longer owns this diagnosis execution."""


class DiagnosisClaimUnavailableError(RuntimeError):
    """Database failure before the worker knows it has an execution lease."""


class CheckpointConfigurationError(RuntimeError):
    """Checkpoint storage cannot participate in the diagnosis authority transaction."""


def _assert_execution_owner(job: Any, execution_token: str | None) -> None:
    if execution_token is None:
        return  # Administrative writes do not impersonate a worker execution.
    value = job.get if isinstance(job, dict) else lambda key: getattr(job, key, None)
    lease = _parse_datetime(value("lease_expires_at")) if job is not None else None
    if (
        job is None
        or value("execution_token") != execution_token
        or value("status") != "running"
        or lease is None or lease <= utc_now()
    ):
        raise DiagnosisLeaseLostError("diagnosis execution lease was lost")


def utc_now() -> datetime:
    return datetime.now(UTC)


def _redelivery(job, values):
    if values.get("trigger") != "alertmanager":
        return False
    now = utc_now()
    memory = isinstance(job, dict)
    read = job.get if memory else lambda key: getattr(job, key)
    changes = {"notification_count": (read("notification_count") or 1) + 1,
               "last_notified_at": now.isoformat() if memory else now}
    severity = (values.get("severity") or "").lower()
    escalate = severity == "critical" and (read("severity") or "").lower() != severity
    if severity == "critical" or (severity not in {"info", "warning"} and
                                  (read("severity") or "").lower() in {"info", "warning"}):
        changes["severity"] = severity or "unknown"
    if memory:
        job.update(changes)
    else:
        for name, value in changes.items():
            setattr(job, name, value)
        # A notification must not renew stale retry/worker timestamps through onupdate.
        flag_modified(job, "updated_at")
    return escalate


async def _record_redelivery(session, existing, values):
    if _redelivery(existing, values):
        await session.execute(update(OutboxEvent).where(
            OutboxEvent.diagnosis_id == existing.diagnosis_id,
            OutboxEvent.task_name == DIAGNOSIS_TASK_NAME,
            OutboxEvent.status == "pending",
        ).values(queue_name=config.celery_critical_queue))


def _accumulate_usage(job, usage):
    """Apply one attempt's observed usage inside the same fenced completion write."""
    if not usage or not usage.calls_with_usage:
        return {}
    read = job.get if isinstance(job, dict) else lambda key: getattr(job, key)
    return {
        "metered_calls": (read("metered_calls") or 0) + usage.calls_with_usage,
        "input_tokens": (read("input_tokens") or 0) + usage.input_tokens,
        "output_tokens": (read("output_tokens") or 0) + usage.output_tokens,
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _parse_datetime(value: str | datetime | None) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _failed_attempt(
    diagnosis_id: str, severity: str | None, attempt_count: int, error: str, now: datetime,
    *, recovering: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Plan one atomic job update and message. A delivery does not reset the budget."""
    error = redact_sensitive(error)[:2048]
    changes: dict[str, Any] = {"error": error, "updated_at": now, "completed_at": None}
    # Revoke both ownership fields for every outcome, including a delayed retry.
    changes.update(execution_token=None, lease_expires_at=None)
    if attempt_count > config.celery_task_max_retries:
        changes.update(status="dead_lettered", dead_lettered_at=now, completed_at=now)
        return changes, {
            "event_type": "diagnosis.dead_lettered",
            "task_name": DEAD_LETTER_TASK_NAME,
            "queue_name": config.celery_dead_letter_queue,
            "available_at": now,
            "payload": {
                "diagnosis_id": diagnosis_id, "error": error, "retries": attempt_count - 1,
                "failed_at": now.isoformat(),
            },
        }
    # A recovery already waited for a lease or a legacy countdown to expire.
    delay = 0 if recovering else min(300, 10 * 2 ** min(5, max(0, attempt_count - 1)))
    changes["status"] = "queued" if recovering else "retrying"
    return changes, {
        "event_type": "diagnosis.recovered" if recovering else "diagnosis.retry",
        "task_name": DIAGNOSIS_TASK_NAME,
        "queue_name": (config.celery_critical_queue if (severity or "").lower() == "critical"
                       else config.celery_default_queue),
        "available_at": now + timedelta(seconds=delay),
        "payload": {"diagnosis_id": diagnosis_id, "attempt": attempt_count},
    }


def _recovery_error(status: str, error: str | None) -> str:
    if status == "running":
        return "diagnosis execution lease expired"
    return error or "diagnosis retry was not delivered"


def retry_delivery_id(diagnosis_id: str, attempt: int) -> str:
    return f"{diagnosis_id}:after:{attempt}"


def _stale_delivery(diagnosis_id: str, task_id: str, status: str, attempts: int) -> bool:
    # Only the publisher's wire IDs carry a generation. Jobs already delivered
    # by the previous version can still enter through the legacy recovery path.
    if task_id.startswith(f"{diagnosis_id}:after:"):
        return task_id != retry_delivery_id(diagnosis_id, attempts)
    return task_id == diagnosis_id and status == "retrying" and attempts > 0


def _event_report(event: dict[str, Any]) -> str:
    if event.get("type") == "report":
        return str(event.get("report", ""))
    if event.get('type') == 'error' and event.get('diagnosis_result'):
        return str(event.get('response', ''))
    if event.get("type") == "complete":
        if event.get("response"):
            return str(event["response"])
        diagnosis = event.get("diagnosis")
        if isinstance(diagnosis, dict):
            return str(diagnosis.get("report", ""))
    return ""


class DiagnosisRepository(Protocol):
    def checkpoint_write_guard(self, diagnosis_id: str, execution_token: str, *, connection=None): ...
    async def create_or_get_job(self, values: dict[str, Any]) -> tuple[dict[str, Any], bool]: ...

    async def create_or_get_job_and_enqueue(
        self, values: dict[str, Any], queue_name: str
    ) -> tuple[dict[str, Any], bool]: ...

    async def requeue_interrupted(self, diagnosis_id: str, queue_name: str) -> bool: ...

    async def requeue_dead_lettered(self, diagnosis_id: str, queue_name: str) -> bool: ...

    async def claim_job(
        self, diagnosis_id: str, celery_task_id: str, worker_name: str,
        *, execution_token: str | None = None,
    ) -> ClaimResult: ...

    async def heartbeat(self, diagnosis_id: str, celery_task_id: str, *, execution_token: str | None = None) -> bool: ...

    async def prepare_retry(self, diagnosis_id: str, error: str, *, execution_token: str | None = None) -> None: ...

    async def recover_stalled(self, limit: int = 20) -> int: ...

    async def mark_dead_lettered(self, diagnosis_id: str, error: str, *, execution_token: str | None = None) -> None: ...

    async def update_job(self, diagnosis_id: str, *, execution_token: str | None = None, **values: Any) -> None: ...

    async def record_event(self, diagnosis_id: str, event: dict[str, Any], *, execution_token: str | None = None) -> None: ...

    async def skip_remaining_steps(self, diagnosis_id: str, reason: str, *, execution_token: str | None = None) -> None: ...

    async def mark_resolved(self, alert: AlertmanagerAlert, *, source: str | None = None,
                            event_key: str | None = None) -> None: ...

    async def mark_incomplete_as_interrupted(self) -> int: ...

    async def reset_interrupted(self, diagnosis_id: str) -> None: ...

    async def claim_outbox(self, publisher_id: str, limit: int = 20) -> list[dict[str, Any]]: ...

    async def mark_outbox_published(self, event_id: int, *, claim=None) -> bool: ...

    async def mark_outbox_failed(self, event_id: int, error: str, *, claim=None) -> bool: ...

    async def get_job(self, diagnosis_id: str) -> dict[str, Any] | None: ...

    async def list_jobs(self, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]: ...

    async def get_job_stream(self, diagnosis_id: str, *, after_id: int = 0, limit: int = 100) -> dict[str, Any] | None: ...

    async def reserve_model_budget(self, diagnosis_id: str, *, execution_token: str,
                                   input_bytes: int, max_calls: int, max_input_bytes: int) -> bool: ...

    async def get_operational_metrics(self) -> dict[str, Any]: ...


class InMemoryDiagnosisRepository:
    """Test double that models the same queue and lease semantics as PostgreSQL."""

    def __init__(self) -> None:
        self._jobs: dict[str, dict[str, Any]] = {}
        self._event_index: dict[str, str] = {}
        self._early: dict[str, tuple[str, datetime]] = {}
        self._outbox: dict[int, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._evidence_id = 0
        self._outbox_id = 0

    @asynccontextmanager
    async def checkpoint_write_guard(self, diagnosis_id, execution_token, *, connection=None):
        if connection is not None:
            raise CheckpointConfigurationError("durable checkpoints require SQL diagnosis ownership")
        async with self._lock:
            job = self._jobs.get(diagnosis_id)
            _assert_execution_owner(job, execution_token)
            if not execution_token or job.get("status") != "running":
                raise DiagnosisLeaseLostError("diagnosis is no longer running")
            yield

    def _new_job(self, values: dict[str, Any]) -> dict[str, Any]:
        now = utc_now().isoformat()
        unclaimed_identity = None
        resolution = None
        if values.get("trigger") == "alertmanager":
            early = self._early.pop(pending.cycle_digest(values["event_key"]), None)
            if early and early[1] > utc_now():
                resolution = early[0]
        return {
            **copy.deepcopy(values),
            "events": [],
            "steps": [],
            "evidence": [],
            "report": "",
            "error": None,
            "celery_task_id": None,
            "execution_token": unclaimed_identity,
            "worker_name": None,
            "attempt_count": 0,
            "notification_count": 1,
            "model_calls": 0,
            "model_input_bytes": 0,
            "heartbeat_at": None,
            "lease_expires_at": None,
            "created_at": now,
            "updated_at": now,
            "started_at": None,
            "completed_at": None,
            "dead_lettered_at": None,
            "resolved_at": resolution,
            **({"alert_status": "resolved"} if resolution else {}),
        }

    def _enqueue(self, diagnosis_id: str, queue_name: str, **overrides: Any) -> None:
        self._outbox_id += 1
        now = utc_now().isoformat()
        self._outbox[self._outbox_id] = {
            "id": self._outbox_id,
            "diagnosis_id": diagnosis_id,
            "event_type": "diagnosis.requested",
            "task_name": DIAGNOSIS_TASK_NAME,
            "queue_name": queue_name,
            "payload": {"diagnosis_id": diagnosis_id},
            "status": "pending",
            "attempts": 0,
            "available_at": now,
            "locked_by": None,
            "locked_at": None,
            "published_at": None,
            "last_error": None,
            "created_at": now,
            "updated_at": now,
            **overrides,
        }

    def _record_redelivery(self, job_id, values):
        if _redelivery(self._jobs[job_id], values):
            for event in self._outbox.values():
                if (event["diagnosis_id"] == job_id and event["status"] == "pending"
                        and event["task_name"] == DIAGNOSIS_TASK_NAME):
                    event["queue_name"] = config.celery_critical_queue

    async def create_or_get_job(self, values: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        async with self._lock:
            existing_id = self._event_index.get(values["event_key"])
            if not existing_id and not values.get("ingest_source"):
                existing_id = next((key for key, job in self._jobs.items()
                                    if _same_alert_period(job, values)), None)
            if existing_id:
                self._record_redelivery(existing_id, values)
                return copy.deepcopy(self._jobs[existing_id]), False
            job = self._new_job(values)
            self._jobs[job["diagnosis_id"]] = job
            self._event_index[job["event_key"]] = job["diagnosis_id"]
            return copy.deepcopy(job), True

    async def create_or_get_job_and_enqueue(
        self, values: dict[str, Any], queue_name: str
    ) -> tuple[dict[str, Any], bool]:
        async with self._lock:
            existing_id = self._event_index.get(values["event_key"])
            if not existing_id and not values.get("ingest_source"):
                existing_id = next((key for key, job in self._jobs.items()
                                    if _same_alert_period(job, values)), None)
            if existing_id:
                self._record_redelivery(existing_id, values)
                return copy.deepcopy(self._jobs[existing_id]), False
            job = self._new_job(values)
            self._jobs[job["diagnosis_id"]] = job
            self._event_index[job["event_key"]] = job["diagnosis_id"]
            self._enqueue(job["diagnosis_id"], queue_name)
            return copy.deepcopy(job), True

    async def requeue_dead_lettered(self, diagnosis_id: str, queue_name: str) -> bool:
        async with self._lock:
            job = self._jobs.get(diagnosis_id)
            if not job or job["status"] != "dead_lettered":
                return False
            job.update(status="queued", error=None, execution_token=None,
                       lease_expires_at=None, completed_at=None, dead_lettered_at=None,
                       updated_at=utc_now().isoformat())
            self._enqueue(diagnosis_id, queue_name)
            return True

    async def requeue_interrupted(self, diagnosis_id: str, queue_name: str) -> bool:
        async with self._lock:
            job = self._jobs.get(diagnosis_id)
            if not job or job["status"] != "interrupted":
                return False
            if job["attempt_count"] > config.celery_task_max_retries:
                self._settle_attempt(job, job.get("error") or "diagnosis interrupted", utc_now())
                return False
            job.update(
                status="queued",
                execution_token=None,
                error=None,
                completed_at=None,
                lease_expires_at=None,
                updated_at=utc_now().isoformat(),
            )
            self._enqueue(diagnosis_id, queue_name)
            return True

    async def claim_job(
        self, diagnosis_id: str, celery_task_id: str, worker_name: str,
        *, execution_token: str | None = None,
    ) -> ClaimResult:
        async with self._lock:
            job = self._jobs.get(diagnosis_id)
            if not job:
                return "missing"
            if job["status"] == "dead_lettered":
                return "dead_lettered"
            if job["status"] == "completed":
                return "completed"
            if _stale_delivery(diagnosis_id, celery_task_id, job["status"], job["attempt_count"]):
                return "busy"
            lease = _parse_datetime(job.get("lease_expires_at"))
            if job["status"] == "running" and lease and lease > utc_now():
                return "busy"
            if (job["status"] in {"running", "retrying", "interrupted"}
                    and job["attempt_count"] > config.celery_task_max_retries):
                # Late redelivery must not bypass recovery's dead-letter decision.
                return "busy"
            if job["status"] not in {"queued", "retrying", "interrupted", "running"}:
                return "busy"
            now = utc_now()
            job.update(
                status="running",
                error=None,
                celery_task_id=celery_task_id,
                execution_token=execution_token or uuid4().hex,
                worker_name=worker_name,
                attempt_count=int(job.get("attempt_count", 0)) + 1,
                started_at=job.get("started_at") or now.isoformat(),
                completed_at=None,
                heartbeat_at=now.isoformat(),
                lease_expires_at=(
                    now + timedelta(seconds=config.diagnosis_lease_seconds)
                ).isoformat(),
                updated_at=now.isoformat(),
            )
            job['diagnosis_result'] = None
            job["execution_history"] = start_attempt(job.get("execution_history"), job["attempt_count"], now)
            return "claimed"

    async def heartbeat(self, diagnosis_id: str, celery_task_id: str, *, execution_token: str | None = None) -> bool:
        async with self._lock:
            job = self._jobs.get(diagnosis_id)
            if not job or job.get("celery_task_id") != celery_task_id or job["status"] != "running":
                return False
            try:
                _assert_execution_owner(job, execution_token)
            except DiagnosisLeaseLostError:
                return False
            now = utc_now()
            job["heartbeat_at"] = now.isoformat()
            job["lease_expires_at"] = (
                now + timedelta(seconds=config.diagnosis_lease_seconds)
            ).isoformat()
            job["updated_at"] = now.isoformat()
            return True

    def _settle_attempt(
        self, job: dict[str, Any], error: str, now: datetime, *, recovering: bool = False
    ) -> None:
        changes, event = _failed_attempt(
            job["diagnosis_id"], job.get("severity"), job["attempt_count"], error, now,
            recovering=recovering,
        )
        job["execution_history"] = finish_attempt(job.get("execution_history"), "lease_lost" if recovering else changes["status"], now)
        job.update(_json_safe(changes))
        self._enqueue(job["diagnosis_id"], **_json_safe(event))

    async def prepare_retry(self, diagnosis_id: str, error: str, *, execution_token: str | None = None) -> None:
        async with self._lock:
            job = self._jobs.get(diagnosis_id)
            _assert_execution_owner(job, execution_token)
            if job and job["status"] in {"running", "queued"}:
                self._settle_attempt(job, error, utc_now())

    async def recover_stalled(self, limit: int = 20) -> int:
        _validate_page(limit)
        async with self._lock:
            now = utc_now()
            stale_keys = islice((k for k, (_, expires) in self._early.items() if expires <= now),
                                pending.CLEANUP_LIMIT)
            for key in list(stale_keys):
                del self._early[key]
            cutoff = now - timedelta(seconds=config.diagnosis_retry_stale_seconds)
            recovered = 0
            for job in self._jobs.values():
                lease = _parse_datetime(job.get("lease_expires_at"))
                expired = job["status"] == "running" and (lease is None or lease <= now)
                stale = job["status"] == "retrying" and _parse_datetime(job["updated_at"]) <= cutoff
                if not expired and not stale:
                    continue
                if any(
                    event["diagnosis_id"] == job["diagnosis_id"]
                    and event["task_name"] == DIAGNOSIS_TASK_NAME
                    and (event["status"] in {"pending", "publishing"} or (
                        event["event_type"] == "diagnosis.retry"
                        and event["payload"].get("attempt") == job["attempt_count"]
                    ))
                    for event in self._outbox.values()
                ):
                    continue
                self._settle_attempt(
                    job, _recovery_error(job["status"], job.get("error")), now, recovering=True
                )
                recovered += 1
                if recovered == limit:
                    break
            return recovered

    async def mark_dead_lettered(self, diagnosis_id: str, error: str, *, execution_token: str | None = None) -> None:
        await self.update_job(
            diagnosis_id,
            execution_token=execution_token,
            status="dead_lettered",
            error=error,
            dead_lettered_at=utc_now().isoformat(),
            lease_expires_at=None,
        )

    async def update_job(self, diagnosis_id: str, *, execution_token: str | None = None, **values: Any) -> None:
        async with self._lock:
            job = self._jobs.get(diagnosis_id)
            _assert_execution_owner(job, execution_token)
            if not job:
                return
            now = utc_now().isoformat()
            status = values.get("status")
            if status == "running" and not job.get("started_at"):
                job["started_at"] = now
            if status in _TERMINAL_STATES:
                job["completed_at"] = now
                job["execution_history"] = finish_attempt(job.get("execution_history"), status, _parse_datetime(now), values.get("usage"))
                job["lease_expires_at"] = None
                if status != "completed":  # Successful execution ID remains an audit link.
                    job["execution_token"] = None
            if not status and values.get("usage") and job.get("execution_history"):
                job["execution_history"][-1]["models"] = list(getattr(values["usage"], "model_spans", []))[:100]
            job.update(_accumulate_usage(job, values.pop("usage", None)))
            job.update(copy.deepcopy(values))
            job["updated_at"] = now

    async def record_event(self, diagnosis_id: str, event: dict[str, Any], *, execution_token: str | None = None) -> None:
        async with self._lock:
            job = self._jobs.get(diagnosis_id)
            _assert_execution_owner(job, execution_token)
            if not job:
                return
            safe_event = _json_safe(event)
            event_type = str(event.get("type", "event"))
            step_id: int | None = None
            if event_type == "plan":
                pending_names = {s["name"] for s in job["steps"] if s["status"] == "planned"}
                for name in event.get("plan", []):
                    if str(name) in pending_names:
                        continue
                    job["steps"].append(
                        {
                            "id": len(job["steps"]) + 1,
                            "sequence": len(job["steps"]) + 1,
                            "name": str(name),
                            "stage": str(event.get("stage", "planner")),
                            "status": "planned",
                            "result": None,
                            "created_at": utc_now().isoformat(),
                            "started_at": None,
                            "completed_at": None,
                        }
                    )
                    pending_names.add(str(name))
            elif event_type == "step_complete":
                name = str(event.get("current_step", "unknown step"))
                step = next(
                    (s for s in job["steps"] if s["status"] == "planned" and s["name"] == name),
                    None,
                )
                if step is None:
                    step = {
                        "id": len(job["steps"]) + 1,
                        "sequence": len(job["steps"]) + 1,
                        "name": name,
                        "stage": str(event.get("stage", "executor")),
                        "status": "planned",
                        "result": None,
                        "created_at": utc_now().isoformat(),
                        "started_at": None,
                        "completed_at": None,
                    }
                    job["steps"].append(step)
                step["status"] = "completed"
                step["result"] = str(event.get("result", ""))
                step["started_at"] = step["started_at"] or utc_now().isoformat()
                step["completed_at"] = utc_now().isoformat()
                step_id = step["id"]
            elif event_type == "report" and event.get("skipped_steps"):
                skipped_names = {str(name) for name in event["skipped_steps"]}
                reason = (
                    "未发现活跃告警，后续告警排查步骤不适用于当前场景"
                    if event.get("termination_reason") == "no_active_alerts"
                    else "工作流已有足够证据并提前结束"
                )
                now = utc_now().isoformat()
                for item in job["steps"]:
                    if item["status"] == "planned" and item["name"] in skipped_names:
                        item["status"] = "skipped"
                        item["result"] = reason
                        item["completed_at"] = now

            self._evidence_id += 1
            evidence = {
                "id": self._evidence_id,
                "step_id": step_id,
                "evidence_type": event_type,
                "source": str(event.get("stage", "aiops")),
                "payload": safe_event,
                "collected_at": utc_now().isoformat(),
            }
            job["evidence"].append(evidence)
            for tool_item in event.get("tool_evidence", []):
                self._evidence_id += 1
                item = _json_safe(tool_item)
                job["evidence"].append(
                    {
                        "id": self._evidence_id,
                        "step_id": step_id,
                        "evidence_type": str(item.get("evidence_type", "tool")),
                        "source": str(item.get("source", "unknown_tool")),
                        "payload": item,
                        "collected_at": utc_now().isoformat(),
                    }
                )
            job["events"].append(safe_event)
            report = _event_report(event)
            if report:
                job["report"] = report
                job['diagnosis_result'] = copy.deepcopy(event.get('diagnosis_result'))
            job["updated_at"] = utc_now().isoformat()

    async def skip_remaining_steps(self, diagnosis_id: str, reason: str, *, execution_token: str | None = None) -> None:
        async with self._lock:
            job = self._jobs.get(diagnosis_id)
            _assert_execution_owner(job, execution_token)
            if not job:
                return
            now = utc_now().isoformat()
            for step in job["steps"]:
                if step["status"] == "planned":
                    step["status"] = "skipped"
                    step["result"] = reason
                    step["completed_at"] = now
            job["updated_at"] = now

    async def mark_resolved(self, alert: AlertmanagerAlert, *, source: str | None = None,
                            event_key: str | None = None) -> None:
        key = _resolution_key(alert, source, event_key)
        async with self._lock:
            matched = False
            for job in self._jobs.values():
                if job.get("ingest_source") != source or (source and job["event_key"] != key):
                    continue
                if job.get("trigger") != "alertmanager" or not _matches_alert(job, alert):
                    continue
                matched = True
                if job.get("alert_status") == "firing":
                    job["alert_status"] = "resolved"
                    job["resolved_at"] = alert.ends_at
                    job["updated_at"] = utc_now().isoformat()
            if not matched:
                digest = pending.cycle_digest(key)
                now = utc_now()
                if digest not in self._early or self._early[digest][1] <= now:
                    self._early[digest] = (alert.ends_at, now + pending.RETENTION)

    async def mark_incomplete_as_interrupted(self) -> int:
        async with self._lock:
            count = 0
            for job in self._jobs.values():
                if job["status"] in {"queued", "running"}:
                    job["status"] = "interrupted"
                    job["error"] = "application restarted before diagnosis completed"
                    job["completed_at"] = utc_now().isoformat()
                    job["lease_expires_at"] = None
                    job["execution_token"] = None
                    job["updated_at"] = utc_now().isoformat()
                    count += 1
            return count

    async def reset_interrupted(self, diagnosis_id: str) -> None:
        await self.update_job(
            diagnosis_id, status="queued", error=None, started_at=None, completed_at=None,
            execution_token=None,
        )

    async def claim_outbox(self, publisher_id: str, limit: int = 20) -> list[dict[str, Any]]:
        async with self._lock:
            now = utc_now()
            claimed: list[dict[str, Any]] = []
            for event in self._outbox.values():
                if len(claimed) >= limit:
                    break
                if event["status"] != "pending" and not (
                    event["status"] == "publishing" and _parse_datetime(event["locked_at"]) < now - timedelta(minutes=5)
                ):
                    continue
                if _parse_datetime(event["available_at"]) > now:
                    continue
                event.update(
                    status="publishing",
                    locked_by=publisher_id,
                    locked_at=now.isoformat(),
                    attempts=event["attempts"] + 1,
                    updated_at=now.isoformat(),
                )
                claimed.append(copy.deepcopy(event))
            return claimed

    async def mark_outbox_published(self, event_id: int, *, claim=None) -> bool:
        async with self._lock:
            event = self._outbox[event_id]
            if event["status"] != "publishing" or (claim and claim != (event["locked_by"], event["attempts"])):
                return False
            now = utc_now().isoformat()
            event.update(status="published", published_at=now, updated_at=now, last_error=None, locked_by=None, locked_at=None)
            return True

    async def mark_outbox_failed(self, event_id: int, error: str, *, claim=None) -> bool:
        async with self._lock:
            event = self._outbox[event_id]
            if event["status"] != "publishing" or (claim and claim != (event["locked_by"], event["attempts"])):
                return False
            delay = min(300, 2 ** min(event["attempts"], 8))
            now = utc_now()
            event.update(
                status="pending",
                available_at=(now + timedelta(seconds=delay)).isoformat(),
                locked_by=None,
                locked_at=None,
                last_error=error,
                updated_at=now.isoformat(),
            )
            return True

    async def get_job(self, diagnosis_id: str) -> dict[str, Any] | None:
        async with self._lock:
            job = self._jobs.get(diagnosis_id)
            return copy.deepcopy(job) if job else None

    async def reserve_model_budget(self, diagnosis_id: str, *, execution_token: str,
                                   input_bytes: int, max_calls: int, max_input_bytes: int) -> bool:
        if input_bytes < 0 or max_calls < 1 or max_input_bytes < 0 or not execution_token:
            return False
        async with self._lock:
            job = self._jobs.get(diagnosis_id)
            try:
                _assert_execution_owner(job, execution_token)
            except DiagnosisLeaseLostError:
                return False
            if job["status"] != "running":
                return False
            if job["model_calls"] >= max_calls or job["model_input_bytes"] + input_bytes > max_input_bytes:
                return False
            job["model_calls"] += 1
            job["model_input_bytes"] += input_bytes
            return True

    async def get_job_stream(self, diagnosis_id: str, *, after_id: int = 0, limit: int = 100) -> dict[str, Any] | None:
        _validate_page(limit)
        if after_id < 0:
            raise ValueError("evidence cursor must be nonnegative")
        async with self._lock:
            job = self._jobs.get(diagnosis_id)
            if not job:
                return None
            # Copy only the requested page, never the accumulated transcript.
            pending = list(islice((item for item in job["evidence"] if item["id"] > after_id), limit + 1))
            terminal = job["status"] in _TERMINAL_STATES
            return {**_summary(job), "error": job.get("error"),
                    "report": job.get("report", "") if terminal else "",
                    "diagnosis_result": copy.deepcopy(job.get("diagnosis_result")) if terminal else None,
                    "evidence": copy.deepcopy(pending[:limit]), "has_more": len(pending) > limit}

    async def list_jobs(self, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        _validate_page(limit, offset)
        async with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda item: (item["created_at"], item["diagnosis_id"]), reverse=True)
            return [copy.deepcopy(_summary(job)) for job in jobs[offset:offset + limit]]

    async def get_operational_metrics(self) -> dict[str, Any]:
        async with self._lock:
            job_counts: dict[str, int] = {}
            expired_leases = 0
            now = utc_now()
            for job in self._jobs.values():
                status = str(job["status"])
                job_counts[status] = job_counts.get(status, 0) + 1
                if status == "running" and (_parse_datetime(job["lease_expires_at"]) or now) <= now:
                    expired_leases += 1
            outbox_counts: dict[str, int] = {}
            pending_times: list[datetime] = []
            waiting_times = [_parse_datetime(job["created_at"]) for job in self._jobs.values()
                             if job["status"] in {"queued", "retrying"}]
            cutoff = utc_now() - timedelta(minutes=10)
            recent_failures = sum(
                item["evidence_type"] == "error"
                and _parse_datetime(item["collected_at"]) >= cutoff
                for job in self._jobs.values() for item in job["evidence"]
            )
            for event in self._outbox.values():
                status = str(event["status"])
                outbox_counts[status] = outbox_counts.get(status, 0) + 1
                delayed = (event["event_type"] == "diagnosis.retry" and not event["attempts"]
                           and _parse_datetime(event["available_at"]) > now)
                if status in {"pending", "publishing"} and not delayed:
                    created_at = _parse_datetime(event["created_at"])
                    if created_at:
                        pending_times.append(created_at)
        oldest_age = 0.0
        if pending_times:
            oldest_age = max(0.0, (utc_now() - min(pending_times)).total_seconds())
        return {
            "job_counts": job_counts,
            "expired_leases": expired_leases,
            "outbox_counts": outbox_counts,
            "outbox_oldest_pending_seconds": oldest_age,
            "recent_failure_count": recent_failures,
            "oldest_waiting_seconds": max(0.0, (utc_now() - min(waiting_times)).total_seconds()) if waiting_times else 0.0,
        }


class SQLAlchemyDiagnosisRepository:
    """PostgreSQL repository used by API, publisher, and Celery workers."""

    def __init__(self, sessions=None) -> None:
        self._sessions = sessions or database_manager.session_factory

    async def _assert_checkpoint_database(self, connection) -> None:
        """Prove both connections share the same PostgreSQL lock domain.

        Comparing hostnames or database names is insufficient (aliases and cloned
        databases exist). A fresh transaction-scoped advisory lock is observable
        only in the exact database holding it. No persistent schema is needed.
        """
        lock_key = secrets.randbits(63)
        async with self._sessions.begin() as session:
            await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
            relation = await session.scalar(text("SELECT to_regclass('diagnosis_jobs')::oid"))
            async with connection.transaction():
                async with connection.cursor() as cursor:
                    await cursor.execute(
                        "SELECT pg_try_advisory_xact_lock(%s) AS acquired, "
                        "to_regclass('diagnosis_jobs')::oid AS relation", (lock_key,),
                    )
                    row = await cursor.fetchone()
                    acquired = row["acquired"] if isinstance(row, dict) else row[0]
                    if acquired:
                        raise CheckpointConfigurationError(
                            "diagnosis checkpoints and jobs must use the same PostgreSQL database"
                        )
                    checkpoint_relation = row["relation"] if isinstance(row, dict) else row[1]
                    if relation is None or checkpoint_relation != relation:
                        raise CheckpointConfigurationError(
                            "checkpoint connection must resolve the same diagnosis ownership table"
                        )

    @asynccontextmanager
    async def checkpoint_write_guard(self, diagnosis_id, execution_token, *, connection=None):
        if connection is None:
            async with self._sessions.begin() as session:
                job = await session.get(DiagnosisJob, diagnosis_id, with_for_update=True)
                _assert_execution_owner(job, execution_token)
                if not execution_token or job.status != "running":
                    raise DiagnosisLeaseLostError("diagnosis is no longer running")
                yield
            return
        await self._assert_checkpoint_database(connection)
        # Ownership lock and checkpoint SQL commit/rollback on one connection.
        # Losing this connection cannot leave an independently committing saver.
        async with connection.transaction():
            await connection.execute("SET LOCAL lock_timeout = '5s'")
            await connection.execute("SET LOCAL statement_timeout = '15s'")
            await connection.execute("SET LOCAL idle_in_transaction_session_timeout = '15s'")
            async with connection.cursor() as cursor:
                await cursor.execute(
                    "SELECT status, execution_token, lease_expires_at FROM diagnosis_jobs "
                    "WHERE diagnosis_id = %s FOR UPDATE", (diagnosis_id,),
                )
                job = await cursor.fetchone()
            _assert_execution_owner(job, execution_token)
            if not execution_token or job["status"] != "running":
                raise DiagnosisLeaseLostError("diagnosis is no longer running")
            yield

    @staticmethod
    def _new_job(values: dict[str, Any]) -> DiagnosisJob:
        return DiagnosisJob(
            diagnosis_id=values["diagnosis_id"],
            event_key=values["event_key"],
            ingest_source=values.get("ingest_source"),
            ingest_environment=values.get("ingest_environment"),
            ingest_revision=values.get("ingest_revision"),
            fingerprint=values.get("fingerprint"),
            trigger=values.get("trigger", "alertmanager"),
            status=values.get("status", "queued"),
            alert_status=values.get("alert_status", "firing"),
            service=values.get("service", "unknown"),
            alert_name=values.get("alert_name"),
            severity=values.get("severity"),
            alert_payload=_json_safe(values.get("alert", {})),
        )

    @staticmethod
    def _new_outbox(diagnosis_id: str, queue_name: str) -> OutboxEvent:
        return OutboxEvent(
            diagnosis_id=diagnosis_id,
            event_type="diagnosis.requested",
            task_name=DIAGNOSIS_TASK_NAME,
            queue_name=queue_name,
            payload={"diagnosis_id": diagnosis_id},
            status="pending",
            attempts=0,
            available_at=utc_now(),
        )

    async def create_or_get_job(self, values: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        return await self._create(values, queue_name=None)

    async def create_or_get_job_and_enqueue(
        self, values: dict[str, Any], queue_name: str
    ) -> tuple[dict[str, Any], bool]:
        return await self._create(values, queue_name=queue_name)

    async def _create(
        self, values: dict[str, Any], queue_name: str | None
    ) -> tuple[dict[str, Any], bool]:
        job = self._new_job(values)
        async with self._sessions() as session:
            # Historical IDs included the original timestamp spelling. Match the
            # stored period before insertion rather than rewriting public IDs.
            if values.get("trigger") == "alertmanager":
                digest = pending.cycle_digest(job.event_key)
                await pending.lock_cycle(session, digest)
                try:
                    alert = AlertmanagerAlert.model_validate(values.get("alert", {}))
                except (TypeError, ValueError):
                    # Direct repository callers may have incomplete historical records.
                    alert = None
                existing_id = await _find_period(session, job.event_key, job.ingest_source, alert)
                if existing_id:
                    existing = await session.scalar(select(DiagnosisJob).where(
                        DiagnosisJob.diagnosis_id == existing_id
                    ).with_for_update().execution_options(populate_existing=True).options(selectinload(DiagnosisJob.steps), selectinload(DiagnosisJob.evidence),
                              selectinload(DiagnosisJob.report)))
                    if existing is not None:
                        await _record_redelivery(session, existing, values)
                        result = _job_to_dict(existing)
                        await session.commit()
                        return result, False
                end = await pending.consume(session, digest)
                if end is not None:
                    job.alert_status = "resolved"
                    job.resolved_at = end
            session.add(job)
            if queue_name:
                session.add(self._new_outbox(job.diagnosis_id, queue_name))
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                existing = await session.scalar(
                    select(DiagnosisJob).where(DiagnosisJob.event_key == values["event_key"]).with_for_update()
                )
                if existing is None:
                    raise
                await _record_redelivery(session, existing, values)
                existing_id = existing.diagnosis_id
                await session.commit()
                loaded = await self._load_job(existing_id)
                if loaded is None:  # pragma: no cover
                    raise RuntimeError("existing diagnosis disappeared") from None
                return loaded, False
        created = await self._load_job(job.diagnosis_id)
        if created is None:  # pragma: no cover
            raise RuntimeError(f"diagnosis job was not persisted: {job.diagnosis_id}")
        return created, True

    async def requeue_dead_lettered(self, diagnosis_id: str, queue_name: str) -> bool:
        async with self._sessions.begin() as session:
            job = await session.get(DiagnosisJob, diagnosis_id, with_for_update=True)
            if not job or job.status != "dead_lettered":
                return False
            job.status = "queued"
            job.error = None
            job.execution_token = None
            job.lease_expires_at = None
            job.completed_at = None
            job.dead_lettered_at = None
            job.updated_at = utc_now()
            session.add(self._new_outbox(diagnosis_id, queue_name))
            return True

    async def requeue_interrupted(self, diagnosis_id: str, queue_name: str) -> bool:
        async with self._sessions.begin() as session:
            job = await session.get(DiagnosisJob, diagnosis_id, with_for_update=True)
            if not job or job.status != "interrupted":
                return False
            if job.attempt_count > config.celery_task_max_retries:
                self._settle_attempt(session, job, job.error or "diagnosis interrupted", utc_now())
                return False
            job.status = "queued"
            job.execution_token = None
            job.error = None
            job.completed_at = None
            job.lease_expires_at = None
            job.updated_at = utc_now()
            session.add(self._new_outbox(diagnosis_id, queue_name))
            return True

    @asynccontextmanager
    async def _claim_transaction(self):
        try:
            async with self._sessions.begin() as session:
                yield session
        except (SQLAlchemyError, OSError) as exc:
            # No token may have been committed. Do not classify a brief database
            # outage as a stale worker and acknowledge the original delivery.
            raise DiagnosisClaimUnavailableError("diagnosis claim unavailable") from exc

    async def claim_job(
        self, diagnosis_id: str, celery_task_id: str, worker_name: str,
        *, execution_token: str | None = None,
    ) -> ClaimResult:
        async with self._claim_transaction() as session:
            job = await session.get(DiagnosisJob, diagnosis_id, with_for_update=True)
            if job is None:
                return "missing"
            if job.status == "dead_lettered":
                return "dead_lettered"
            if job.status == "completed":
                return "completed"
            if _stale_delivery(diagnosis_id, celery_task_id, job.status, job.attempt_count):
                return "busy"
            now = utc_now()
            if job.status == "running" and job.lease_expires_at and job.lease_expires_at > now:
                return "busy"
            if (job.status in {"running", "retrying", "interrupted"}
                    and job.attempt_count > config.celery_task_max_retries):
                return "busy"
            if job.status not in {"queued", "retrying", "interrupted", "running"}:
                return "busy"
            job.status = "running"
            job.error = None
            job.celery_task_id = celery_task_id
            job.execution_token = execution_token or uuid4().hex
            previous_report = await session.get(DiagnosisReport, diagnosis_id)
            if previous_report is not None:
                previous_report.structured_result = None
            job.worker_name = worker_name
            job.attempt_count += 1
            job.execution_history = start_attempt(job.execution_history, job.attempt_count, now)
            job.started_at = job.started_at or now
            job.completed_at = None
            job.heartbeat_at = now
            job.lease_expires_at = now + timedelta(seconds=config.diagnosis_lease_seconds)
            job.updated_at = now
            return "claimed"

    async def heartbeat(self, diagnosis_id: str, celery_task_id: str, *, execution_token: str | None = None) -> bool:
        now = utc_now()
        async with self._sessions.begin() as session:
            conditions = [
                DiagnosisJob.diagnosis_id == diagnosis_id,
                DiagnosisJob.celery_task_id == celery_task_id,
                DiagnosisJob.status == "running",
            ]
            if execution_token is not None:
                conditions.extend([
                    DiagnosisJob.execution_token == execution_token,
                    DiagnosisJob.lease_expires_at > now,
                ])
            result = await session.execute(
                update(DiagnosisJob)
                .where(*conditions)
                .values(
                    heartbeat_at=now,
                    lease_expires_at=now + timedelta(seconds=config.diagnosis_lease_seconds),
                    updated_at=now,
                )
            )
            return bool(result.rowcount)

    @staticmethod
    def _settle_attempt(
        session, job: DiagnosisJob, error: str, now: datetime, *, recovering: bool = False
    ) -> None:
        changes, event = _failed_attempt(
            job.diagnosis_id, job.severity, job.attempt_count, error, now, recovering=recovering,
        )
        job.execution_history = finish_attempt(job.execution_history, "lease_lost" if recovering else changes["status"], now)
        for name, value in changes.items():
            setattr(job, name, value)
        session.add(OutboxEvent(diagnosis_id=job.diagnosis_id, status="pending", attempts=0, **event))

    async def prepare_retry(self, diagnosis_id: str, error: str, *, execution_token: str | None = None) -> None:
        async with self._sessions.begin() as session:
            job = await session.get(DiagnosisJob, diagnosis_id, with_for_update=True)
            _assert_execution_owner(job, execution_token)
            if job and job.status in {"running", "queued"}:
                self._settle_attempt(session, job, error, utc_now())

    async def recover_stalled(self, limit: int = 20) -> int:
        """Fence expired workers and repair legacy retries in one bounded transaction."""
        _validate_page(limit)
        now = utc_now()
        cutoff = now - timedelta(seconds=config.diagnosis_retry_stale_seconds)
        expired = (DiagnosisJob.status == "running") & or_(
            DiagnosisJob.lease_expires_at.is_(None), DiagnosisJob.lease_expires_at <= now
        )
        stale = (DiagnosisJob.status == "retrying") & (DiagnosisJob.updated_at <= cutoff)
        # Let the publisher finish any pending delivery. A confirmed retry for
        # this attempt may legitimately be waiting for a consumer in RabbitMQ.
        already_covered = select(OutboxEvent.id).where(
            OutboxEvent.diagnosis_id == DiagnosisJob.diagnosis_id,
            OutboxEvent.task_name == DIAGNOSIS_TASK_NAME,
            or_(
                OutboxEvent.status.in_(("pending", "publishing")),
                (OutboxEvent.event_type == "diagnosis.retry")
                & (OutboxEvent.payload["attempt"].as_integer() == DiagnosisJob.attempt_count),
            ),
        ).exists()
        async with self._sessions.begin() as session:
            await pending.expire(session)
            jobs = list(await session.scalars(
                select(DiagnosisJob)
                .where(or_(expired, stale), ~already_covered)
                .order_by(DiagnosisJob.updated_at, DiagnosisJob.diagnosis_id)
                .with_for_update(skip_locked=True)
                .limit(limit)
            ))
            for job in jobs:
                self._settle_attempt(
                    session, job, _recovery_error(job.status, job.error), now, recovering=True
                )
            return len(jobs)

    async def mark_dead_lettered(self, diagnosis_id: str, error: str, *, execution_token: str | None = None) -> None:
        await self.update_job(
            diagnosis_id,
            execution_token=execution_token,
            status="dead_lettered",
            error=error,
            dead_lettered_at=utc_now(),
            lease_expires_at=None,
        )

    async def update_job(self, diagnosis_id: str, *, execution_token: str | None = None, **values: Any) -> None:
        allowed = {
            "status",
            "alert_status",
            "error",
            "started_at",
            "completed_at",
            "resolved_at",
            "dead_lettered_at",
            "celery_task_id",
            "worker_name",
            "heartbeat_at",
            "lease_expires_at",
        }
        updates = {key: value for key, value in values.items() if key in allowed}
        now = utc_now()
        status = updates.get("status")
        if status == "running" and "started_at" not in updates:
            updates["started_at"] = now
        if status in _TERMINAL_STATES:
            updates.setdefault("completed_at", now)
            updates.setdefault("lease_expires_at", None)
            if status != "completed":
                updates["execution_token"] = None
        for key in (
            "started_at",
            "completed_at",
            "resolved_at",
            "dead_lettered_at",
            "heartbeat_at",
            "lease_expires_at",
        ):
            if key in updates:
                updates[key] = _parse_datetime(updates[key])
        updates["updated_at"] = now
        async with self._sessions.begin() as session:
            if execution_token is not None:
                job = await session.get(DiagnosisJob, diagnosis_id, with_for_update=True)
                _assert_execution_owner(job, execution_token)
                updates.update(_accumulate_usage(job, values.get("usage")))
                if status in _TERMINAL_STATES:
                    updates["execution_history"] = finish_attempt(job.execution_history, status, now, values.get("usage"))
                elif values.get("usage") and job.execution_history:
                    updates["execution_history"] = [*job.execution_history[:-1],
                        dict(job.execution_history[-1], models=list(getattr(values["usage"], "model_spans", []))[:100])]
            await session.execute(
                update(DiagnosisJob)
                .where(DiagnosisJob.diagnosis_id == diagnosis_id)
                .values(**updates)
            )

    async def record_event(self, diagnosis_id: str, event: dict[str, Any], *, execution_token: str | None = None) -> None:
        event_type = str(event.get("type", "event"))
        source = str(event.get("stage", "aiops"))
        now = utc_now()
        async with self._sessions.begin() as session:
            job = await session.get(DiagnosisJob, diagnosis_id, with_for_update=True)
            _assert_execution_owner(job, execution_token)
            if job is None:
                return
            step: DiagnosisStep | None = None
            if event_type == "plan":
                pending_names = set(
                    (
                        await session.scalars(
                            select(DiagnosisStep.name).where(
                                DiagnosisStep.diagnosis_id == diagnosis_id,
                                DiagnosisStep.status == "planned",
                            )
                        )
                    ).all()
                )
                max_sequence = await session.scalar(
                    select(func.max(DiagnosisStep.sequence)).where(
                        DiagnosisStep.diagnosis_id == diagnosis_id
                    )
                )
                sequence = int(max_sequence or 0)
                for name in event.get("plan", []):
                    name = str(name)
                    if name in pending_names:
                        continue
                    sequence += 1
                    session.add(
                        DiagnosisStep(
                            diagnosis_id=diagnosis_id,
                            sequence=sequence,
                            name=name,
                            stage=source,
                            status="planned",
                        )
                    )
                    pending_names.add(name)
            elif event_type == "step_complete":
                name = str(event.get("current_step", "unknown step"))
                step = await session.scalar(
                    select(DiagnosisStep)
                    .where(
                        DiagnosisStep.diagnosis_id == diagnosis_id,
                        DiagnosisStep.name == name,
                        DiagnosisStep.status == "planned",
                    )
                    .order_by(DiagnosisStep.sequence)
                    .limit(1)
                )
                if step is None:
                    max_sequence = await session.scalar(
                        select(func.max(DiagnosisStep.sequence)).where(
                            DiagnosisStep.diagnosis_id == diagnosis_id
                        )
                    )
                    step = DiagnosisStep(
                        diagnosis_id=diagnosis_id,
                        sequence=int(max_sequence or 0) + 1,
                        name=name,
                        stage=source,
                        status="planned",
                    )
                    session.add(step)
                step.status = "completed"
                step.result = str(event.get("result", ""))
                step.started_at = step.started_at or now
                step.completed_at = now
                await session.flush()
            elif event_type == "report" and event.get("skipped_steps"):
                skipped_names = [str(name) for name in event["skipped_steps"]]
                reason = (
                    "未发现活跃告警，后续告警排查步骤不适用于当前场景"
                    if event.get("termination_reason") == "no_active_alerts"
                    else "工作流已有足够证据并提前结束"
                )
                await session.execute(
                    update(DiagnosisStep)
                    .where(
                        DiagnosisStep.diagnosis_id == diagnosis_id,
                        DiagnosisStep.status == "planned",
                        DiagnosisStep.name.in_(skipped_names),
                    )
                    .values(status="skipped", result=reason, completed_at=now)
                )
            session.add(
                DiagnosisEvidence(
                    diagnosis_id=diagnosis_id,
                    attempt=job.attempt_count,
                    step_id=step.id if step else None,
                    evidence_type=event_type,
                    source=source,
                    payload=_json_safe(event),
                    collected_at=now,
                )
            )
            for tool_item in event.get("tool_evidence", []):
                item = _json_safe(tool_item)
                session.add(
                    DiagnosisEvidence(
                        diagnosis_id=diagnosis_id,
                        attempt=job.attempt_count,
                        step_id=step.id if step else None,
                        evidence_type=str(item.get("evidence_type", "tool")),
                        source=str(item.get("source", "unknown_tool")),
                        payload=item,
                        collected_at=now,
                    )
                )
            report_content = _event_report(event)
            if report_content:
                report = await session.get(DiagnosisReport, diagnosis_id)
                if report is None:
                    session.add(
                        DiagnosisReport(
                            diagnosis_id=diagnosis_id,
                            content=report_content,
                            structured_result=event.get('diagnosis_result'),
                            format="markdown",
                        )
                    )
                else:
                    report.content = report_content
                    report.structured_result = event.get('diagnosis_result')
                    report.updated_at = now
            job.updated_at = now

    async def skip_remaining_steps(self, diagnosis_id: str, reason: str, *, execution_token: str | None = None) -> None:
        now = utc_now()
        async with self._sessions.begin() as session:
            if execution_token is not None:
                job = await session.get(DiagnosisJob, diagnosis_id, with_for_update=True)
                _assert_execution_owner(job, execution_token)
            await session.execute(
                update(DiagnosisStep)
                .where(
                    DiagnosisStep.diagnosis_id == diagnosis_id,
                    DiagnosisStep.status == "planned",
                )
                .values(status="skipped", result=reason, completed_at=now)
            )

    async def mark_resolved(self, alert: AlertmanagerAlert, *, source: str | None = None,
                            event_key: str | None = None) -> None:
        key = _resolution_key(alert, source, event_key)
        digest = pending.cycle_digest(key)
        async with self._sessions.begin() as session:
            await pending.lock_cycle(session, digest)
            job_id = await _find_period(session, key, source, alert)
            end = datetime.fromisoformat(alert.ends_at.replace("Z", "+00:00"))
            if job_id is None:
                await pending.remember(session, digest, end)
                return
            # A duplicate resolution is a no-op. Never leave a fresh pending
            # marker for an already closed period.
            await session.execute(
                update(DiagnosisJob)
                .where(DiagnosisJob.diagnosis_id == job_id, DiagnosisJob.alert_status == "firing")
                .values(alert_status="resolved", resolved_at=end, updated_at=utc_now())
            )

    async def mark_incomplete_as_interrupted(self) -> int:
        now = utc_now()
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(DiagnosisJob)
                .where(DiagnosisJob.status.in_(("queued", "running")))
                .values(
                    status="interrupted",
                    error="application restarted before diagnosis completed",
                    completed_at=now,
                    lease_expires_at=None,
                    execution_token=None,
                    updated_at=now,
                )
            )
            return int(result.rowcount or 0)

    async def reset_interrupted(self, diagnosis_id: str) -> None:
        async with self._sessions.begin() as session:
            await session.execute(
                update(DiagnosisJob)
                .where(
                    DiagnosisJob.diagnosis_id == diagnosis_id,
                    DiagnosisJob.status == "interrupted",
                )
                .values(
                    status="queued",
                    error=None,
                    started_at=None,
                    completed_at=None,
                    lease_expires_at=None,
                    execution_token=None,
                    updated_at=utc_now(),
                )
            )

    async def claim_outbox(self, publisher_id: str, limit: int = 20) -> list[dict[str, Any]]:
        now = utc_now()
        stale_lock = now - timedelta(minutes=5)
        async with self._sessions.begin() as session:
            events = list(
                (
                    await session.scalars(
                        select(OutboxEvent)
                        .where(
                            OutboxEvent.available_at <= now,
                            or_(
                                OutboxEvent.status == "pending",
                                (
                                    (OutboxEvent.status == "publishing")
                                    & (OutboxEvent.locked_at < stale_lock)
                                ),
                            ),
                        )
                        .order_by(OutboxEvent.created_at)
                        .with_for_update(skip_locked=True)
                        .limit(limit)
                    )
                ).all()
            )
            result = []
            for event in events:
                event.status = "publishing"
                event.locked_by = publisher_id
                event.locked_at = now
                event.attempts += 1
                event.updated_at = now
                result.append(_outbox_to_dict(event))
            return result

    async def mark_outbox_published(self, event_id: int, *, claim=None) -> bool:
        now = utc_now()
        guard = [OutboxEvent.status == "publishing"]
        if claim:
            guard.extend([OutboxEvent.locked_by == claim[0], OutboxEvent.attempts == claim[1]])
        async with self._sessions.begin() as session:
            result = await session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.id == event_id, *guard)
                .values(
                    status="published",
                    published_at=now,
                    locked_by=None,
                    locked_at=None,
                    last_error=None,
                    updated_at=now,
                )
            )

            return result.rowcount == 1

    async def mark_outbox_failed(self, event_id: int, error: str, *, claim=None) -> bool:
        async with self._sessions.begin() as session:
            event = await session.get(OutboxEvent, event_id, with_for_update=True)
            if not event or event.status != "publishing" or (claim and claim != (event.locked_by, event.attempts)):
                return False
            now = utc_now()
            delay = min(300, 2 ** min(event.attempts, 8))
            event.status = "pending"
            event.available_at = now + timedelta(seconds=delay)
            event.locked_by = None
            event.locked_at = None
            event.last_error = error
            event.updated_at = now
            return True

    async def get_job(self, diagnosis_id: str) -> dict[str, Any] | None:
        return await self._load_job(diagnosis_id)

    async def reserve_model_budget(self, diagnosis_id: str, *, execution_token: str,
                                   input_bytes: int, max_calls: int, max_input_bytes: int) -> bool:
        if input_bytes < 0 or max_calls < 1 or max_input_bytes < 0 or not execution_token:
            return False
        async with self._sessions.begin() as session:
            job = await session.get(DiagnosisJob, diagnosis_id, with_for_update=True)
            try:
                _assert_execution_owner(job, execution_token)
            except DiagnosisLeaseLostError:
                return False
            if job.status != "running":
                return False
            if job.model_calls >= max_calls or job.model_input_bytes + input_bytes > max_input_bytes:
                return False
            job.model_calls += 1
            job.model_input_bytes += input_bytes
            return True

    async def get_job_stream(self, diagnosis_id: str, *, after_id: int = 0, limit: int = 100) -> dict[str, Any] | None:
        _validate_page(limit)
        if after_id < 0:
            raise ValueError("evidence cursor must be nonnegative")
        async with self._sessions() as session:
            job = await session.get(DiagnosisJob, diagnosis_id, options=[
                load_only(*(getattr(DiagnosisJob, key) for key in _SUMMARY_FIELDS), DiagnosisJob.error)
            ])
            if job is None:
                return None
            evidence = list((await session.scalars(select(DiagnosisEvidence).where(
                DiagnosisEvidence.diagnosis_id == diagnosis_id, DiagnosisEvidence.id > after_id
            ).order_by(DiagnosisEvidence.id).limit(limit + 1))).all())
            report = None
            if job.status in _TERMINAL_STATES:
                report = await session.get(DiagnosisReport, diagnosis_id)
            return {**_summary(job), "error": job.error, "report": report.content if report else '',
                    'diagnosis_result': report.structured_result if report else None,
                    "evidence": [_evidence_to_dict(item) for item in evidence[:limit]],
                    "has_more": len(evidence) > limit}

    async def list_jobs(self, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        _validate_page(limit, offset)
        async with self._sessions() as session:
            jobs = list(
                (
                    await session.scalars(
                        select(DiagnosisJob)
                        .options(load_only(*(getattr(DiagnosisJob, key) for key in _SUMMARY_FIELDS)))
                        .order_by(DiagnosisJob.created_at.desc(), DiagnosisJob.diagnosis_id.desc())
                        .limit(limit).offset(offset)
                    )
                ).all()
            )
            return [_summary(job) for job in jobs]

    async def get_operational_metrics(self) -> dict[str, Any]:
        async with self._sessions() as session:
            oldest_waiting = await session.scalar(select(func.min(DiagnosisJob.created_at)).where(
                DiagnosisJob.status.in_(("queued", "retrying"))
            ))
            expired_leases = await session.scalar(
                select(func.count()).select_from(DiagnosisJob).where(
                    DiagnosisJob.status == "running",
                    or_(DiagnosisJob.lease_expires_at.is_(None), DiagnosisJob.lease_expires_at <= utc_now()),
                )
            )
            recent_failures = await session.scalar(
                select(func.count()).select_from(DiagnosisEvidence).where(
                    DiagnosisEvidence.evidence_type == "error",
                    DiagnosisEvidence.collected_at >= utc_now() - timedelta(minutes=10),
                )
            )
            job_rows = (
                await session.execute(
                    select(DiagnosisJob.status, func.count()).group_by(DiagnosisJob.status)
                )
            ).all()
            outbox_rows = (
                await session.execute(
                    select(OutboxEvent.status, func.count()).group_by(OutboxEvent.status)
                )
            ).all()
            oldest_pending = await session.scalar(
                select(func.min(OutboxEvent.created_at)).where(
                    OutboxEvent.status.in_(("pending", "publishing")),
                    or_(OutboxEvent.event_type != "diagnosis.retry", OutboxEvent.attempts > 0,
                        OutboxEvent.available_at <= utc_now()),
                )
            )
        oldest_age = 0.0
        if oldest_pending:
            oldest_age = max(0.0, (utc_now() - oldest_pending).total_seconds())
        return {
            "job_counts": {str(status): int(count) for status, count in job_rows},
            "expired_leases": int(expired_leases or 0),
            "recent_failure_count": int(recent_failures or 0),
            "outbox_counts": {str(status): int(count) for status, count in outbox_rows},
            "outbox_oldest_pending_seconds": oldest_age,
            "oldest_waiting_seconds": max(0.0, (utc_now() - oldest_waiting).total_seconds()) if oldest_waiting else 0.0,
        }

    async def _load_job(self, diagnosis_id: str) -> dict[str, Any] | None:
        async with self._sessions() as session:
            job = await session.scalar(
                select(DiagnosisJob)
                .where(DiagnosisJob.diagnosis_id == diagnosis_id)
                .options(
                    selectinload(DiagnosisJob.steps),
                    selectinload(DiagnosisJob.evidence),
                    selectinload(DiagnosisJob.report),
                )
            )
            return _job_to_dict(job) if job else None


def _outbox_to_dict(event: OutboxEvent) -> dict[str, Any]:
    return {
        "id": event.id,
        "diagnosis_id": event.diagnosis_id,
        "event_type": event.event_type,
        "task_name": event.task_name,
        "queue_name": event.queue_name,
        "payload": event.payload,
        "status": event.status,
        "attempts": event.attempts,
    }


def _job_identity(job: DiagnosisJob) -> dict[str, Any]:
    return {"fingerprint": job.fingerprint, "alert": job.alert_payload}


def _matches_alert(job: dict[str, Any], alert: AlertmanagerAlert) -> bool:
    payload = job.get("alert", {})
    if alert.fingerprint:
        if job.get("fingerprint") != alert.fingerprint:
            return False
    elif job.get("fingerprint") or payload.get("labels", {}) != alert.labels:
        return False
    try:
        return canonical_alert_timestamp(payload.get("startsAt", "")) == canonical_alert_timestamp(alert.starts_at)
    except (ValueError, TypeError, OverflowError):
        return False


def _evidence_to_dict(item: DiagnosisEvidence) -> dict[str, Any]:
    return {"id": item.id, "step_id": item.step_id, "evidence_type": item.evidence_type,
            "source": item.source, "payload": item.payload, "collected_at": _iso(item.collected_at)}


def _job_to_dict(job: DiagnosisJob) -> dict[str, Any]:
    steps = [
        {
            "id": step.id,
            "sequence": step.sequence,
            "name": step.name,
            "stage": step.stage,
            "status": step.status,
            "result": step.result,
            "created_at": _iso(step.created_at),
            "started_at": _iso(step.started_at),
            "completed_at": _iso(step.completed_at),
        }
        for step in sorted(job.steps, key=lambda item: item.sequence)
    ]
    evidence = [
        {
            "id": item.id,
            "step_id": item.step_id,
            "evidence_type": item.evidence_type,
            "source": item.source,
            "payload": item.payload,
            "collected_at": _iso(item.collected_at),
        }
        for item in sorted(job.evidence, key=lambda item: item.id)
    ]
    return {
        "diagnosis_id": job.diagnosis_id,
        "event_key": job.event_key,
        "ingest_source": job.ingest_source,
        "ingest_environment": job.ingest_environment,
        "ingest_revision": job.ingest_revision,
        "fingerprint": job.fingerprint,
        "trigger": job.trigger,
        "status": job.status,
        "alert_status": job.alert_status,
        "service": job.service,
        "alert_name": job.alert_name,
        "severity": job.severity,
        "notification_count": job.notification_count,
        "last_notified_at": _iso(job.last_notified_at),
        "alert": job.alert_payload,
        "steps": steps,
        "evidence": evidence,
        "events": [item["payload"] for item in evidence],
        "report": job.report.content if job.report else "",
        'diagnosis_result': job.report.structured_result if job.report else None,
        "error": job.error,
        "celery_task_id": job.celery_task_id,
        "worker_name": job.worker_name,
        "attempt_count": job.attempt_count,
        "model_calls": job.model_calls,
        "model_input_bytes": job.model_input_bytes,
        "heartbeat_at": _iso(job.heartbeat_at),
        "lease_expires_at": _iso(job.lease_expires_at),
        "created_at": _iso(job.created_at),
        "updated_at": _iso(job.updated_at),
        "started_at": _iso(job.started_at),
        "completed_at": _iso(job.completed_at),
        "dead_lettered_at": _iso(job.dead_lettered_at),
        "resolved_at": _iso(job.resolved_at),
    }


diagnosis_repository = SQLAlchemyDiagnosisRepository()
