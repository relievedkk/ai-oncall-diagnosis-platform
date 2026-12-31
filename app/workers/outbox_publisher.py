"""Publish committed PostgreSQL outbox events to RabbitMQ with confirms."""

from __future__ import annotations

import asyncio
import os
import socket
import uuid

from loguru import logger

from app.celery_app import celery_app
from app.config import config
from app.core.operation_trace import traceparent
from app.db.session import database_manager
from app.repositories.diagnosis import (
    DEAD_LETTER_TASK_NAME,
    diagnosis_repository,
    retry_delivery_id,
)
from oncall_ops.pod import PublisherHealth


async def publish_once(publisher_id: str) -> int:
    events = await diagnosis_repository.claim_outbox(publisher_id)
    for event in events:
        owner = {"claim": (publisher_id, event["attempts"])} if "attempts" in event else {}
        stage = "prepare"
        try:
            payload = event["payload"]
            generic_args = payload.get("args")
            if event["task_name"] == DEAD_LETTER_TASK_NAME:
                arguments = {"kwargs": {"payload": payload}}
                task_id = f"dead-{payload['diagnosis_id']}-{payload['retries']}"
            elif isinstance(generic_args, list) and payload.get("task_id"):
                arguments = {"args": generic_args}
                task_id = str(payload["task_id"])
            else:
                arguments = {"args": [payload["diagnosis_id"]]}
                task_id = str(payload["diagnosis_id"])
                if "attempt" in payload:
                    task_id = retry_delivery_id(task_id, int(payload["attempt"]))
            if event["queue_name"] == config.celery_dead_letter_queue:
                routing_key = "dead"
            elif event["queue_name"] == config.celery_remediation_queue:
                routing_key = "remediation"
            elif event["queue_name"] == config.celery_critical_queue:
                routing_key = "critical"
            else:
                routing_key = "default"
            if event.get("diagnosis_id"):
                arguments["headers"] = {"traceparent": traceparent(event["diagnosis_id"], f"outbox:{event['id']}")}
            stage = "broker"
            await asyncio.to_thread(
                celery_app.send_task,
                event["task_name"],
                **arguments,
                task_id=task_id,
                queue=event["queue_name"],
                routing_key=routing_key,
            )
            stage = "confirmation"
            if await diagnosis_repository.mark_outbox_published(event["id"], **owner) is False:
                logger.warning("Outbox ownership changed for event {}", event["id"])
                continue
            logger.info(
                "Published task {} to {} traceparent={}",
                task_id,
                event["queue_name"],
                arguments.get("headers", {}).get("traceparent"),
            )
        except Exception as exc:
            # Transport exceptions may include a full broker URL, payload or SQL
            # values. Keep the failed phase and exception type only.
            failure = f"outbox_{stage}_failed:{type(exc).__name__[:80]}"
            logger.error("Outbox event {} failed ({})", event["id"], failure)
            await diagnosis_repository.mark_outbox_failed(event["id"], failure, **owner)
    return len(events)


async def run_forever() -> None:
    await database_manager.initialize()
    publisher_id = f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    logger.info("Outbox publisher started: {}", publisher_id)
    loop = asyncio.get_running_loop()
    health = PublisherHealth()
    next_recovery = 0.0
    try:
        while not health.stopping:
            if loop.time() >= next_recovery:
                try:
                    count = await diagnosis_repository.recover_stalled(
                        limit=config.diagnosis_recovery_batch_size
                    )
                    if count:
                        logger.warning("Recovered {} stalled diagnosis jobs", count)
                except Exception as exc:
                    logger.error("Diagnosis recovery failed ({}), retrying on the next sweep", type(exc).__name__)
                next_recovery = loop.time() + config.diagnosis_recovery_interval_seconds
            if health.stopping:
                break
            try:
                published = await publish_once(publisher_id)
            except Exception as exc:
                logger.error("Outbox poll failed ({}), will retry", type(exc).__name__)
                published = 0
                health.tick(ready=False)
            else:
                health.tick()
            if not published and not health.stopping:
                await asyncio.sleep(config.outbox_poll_interval_seconds)
    finally:
        health.close()
        await database_manager.close()


if __name__ == "__main__":
    try:
        asyncio.run(run_forever())
    except KeyboardInterrupt:
        logger.info("Outbox publisher stopped")
