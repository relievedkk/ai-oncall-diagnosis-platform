"""Celery task wrapper around the asynchronous diagnosis runner."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import Any, Never
from uuid import uuid4

from celery import Task
from celery.exceptions import Reject
from loguru import logger
from app.core.operation_trace import delivery_parent, verified_parent

from app.celery_app import celery_app
from app.config import config
from app.repositories.diagnosis import (
    DiagnosisClaimUnavailableError,
    DiagnosisLeaseLostError,
    diagnosis_repository,
)
from app.services.diagnosis_runner import (
    DiagnosisBusyError,
    DiagnosisNotFoundError,
    DiagnosisRunner,
)

_worker_loop: asyncio.AbstractEventLoop | None = None
_runner = DiagnosisRunner(diagnosis_repository)


def build_dead_letter_payload(
    diagnosis_id: str,
    error: str,
    retries: int,
) -> dict[str, Any]:
    """Build the durable failure envelope stored in the dead-letter queue."""
    return {
        "diagnosis_id": diagnosis_id,
        "error": error,
        "retries": retries,
        "failed_at": datetime.now(UTC).isoformat(),
    }


def publish_dead_letter(diagnosis_id: str, error: str, retries: int) -> None:
    """Publish a terminal failure for operational inspection and manual replay."""
    celery_app.send_task(
        "app.tasks.diagnosis.dead_letter",
        kwargs={"payload": build_dead_letter_payload(diagnosis_id, error, retries)},
        task_id=f"dead-{diagnosis_id}-{retries}",
        queue=config.celery_dead_letter_queue,
        routing_key="dead",
    )


def _run_async(coroutine):
    global _worker_loop
    if _worker_loop is None or _worker_loop.is_closed():
        _worker_loop = asyncio.new_event_loop()
    return _worker_loop.run_until_complete(coroutine)


def _retry_persistence(task: Task, error: Exception) -> Never:
    retries = int(task.request.retries or 0)
    if retries >= config.diagnosis_delivery_max_retries:
        # No database is available to confirm ownership or store a new Outbox
        # record. Avoid both a final ACK and a hot reject/redeliver loop.
        logger.error("Diagnosis persistence unavailable after {} delivery retries", retries)
        time.sleep(min(60, max(1, config.celery_task_soft_time_limit // 2)))
        raise Reject("diagnosis persistence unavailable", requeue=True) from error
    countdown = min(300, 10 * (2 ** min(5, retries)))
    raise task.retry(
        exc=error, countdown=countdown, max_retries=config.diagnosis_delivery_max_retries
    ) from error


@celery_app.task(
    bind=True,
    name="app.tasks.diagnosis.run_diagnosis",
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=config.diagnosis_delivery_max_retries,
)
def run_diagnosis(self: Task, diagnosis_id: str) -> str:
    """Execute one idempotent diagnosis; PostgreSQL remains the source of truth."""
    task_id = str(self.request.id or diagnosis_id)
    worker_name = str(self.request.hostname or "celery-worker")
    execution_token = uuid4().hex
    token = delivery_parent.set(verified_parent(diagnosis_id, getattr(self.request, "headers", None)))
    try:
        return _run_async(_runner.run(
            diagnosis_id, task_id, worker_name, execution_token=execution_token, retry_managed=True
        ))
    except DiagnosisClaimUnavailableError as exc:
        _retry_persistence(self, exc)
    except DiagnosisLeaseLostError:
        return "lease_lost"
    except DiagnosisNotFoundError:
        logger.error("Discarding task for missing diagnosis: {}", diagnosis_id)
        return "missing"
    except DiagnosisBusyError:
        # A live owner or the bounded lease sweeper is responsible for this job.
        return "busy"
    except Exception as exc:
        try:
            # The repository commits either a delayed retry or a dead letter
            # together with the state change. Never publish a second retry here.
            _run_async(diagnosis_repository.prepare_retry(
                diagnosis_id, str(exc), execution_token=execution_token
            ))
        except DiagnosisLeaseLostError:
            return "lease_lost"
        except Exception as persistence_error:
            _retry_persistence(self, persistence_error)
        return "failure_recorded"
    finally:
        delivery_parent.reset(token)
