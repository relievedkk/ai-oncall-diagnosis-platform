"""Isolated Celery task for idempotent remediation execution."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from celery import Task

from app.config import config
from app.core.metrics import REMEDIATION_ACTION_EVENTS, REMEDIATION_IN_FLIGHT
from app.harness.contracts import (
    ExecutionResult,
    GatewayEvent,
    PreparedAction,
    RemediationMode,
    parse_action_intent,
)
from app.harness.gateway import RemediationGateway, validate_remediation_adapter
from app.harness.scale_control import LIVE_ADAPTER, LIVE_REASON, ScaleControlAdapter
from app.remediation_celery_app import celery_app
from app.services.remediation_service import RemediationService, remediation_service

_worker_loop: asyncio.AbstractEventLoop | None = None
_gateway = RemediationGateway()


async def _control_adapter(action, service, claim_token, recovery):
    principal = action["approved_by"]
    deadline = action["approval_expires_at"]
    if not action["created_at"] <= action["approved_at"] < deadline:
        raise ValueError("invalid approval")
    baseline = await service.validate_scale_grant(
        action,
        principal,
        datetime.now(UTC),
        recovery=recovery,
    )

    async def authorize(rollback: bool) -> None:
        # After the gateway has persisted the preparation or rollback, check
        # ownership and revocation once more immediately before the write.
        current = await service.get_action(action["id"])
        now = datetime.now(UTC)
        if (
            current["worker_name"] != claim_token
            or current["status"] != ("rolling_back" if rollback else "executing")
            or current["approved_by"] != principal
            or now
            >= current["updated_at"] + timedelta(seconds=config.remediation_worker_lease_seconds)
            or now >= deadline + timedelta(seconds=config.remediation_worker_lease_seconds)
            or await service.validate_scale_grant(current, principal, now, recovery=rollback)
            != baseline
        ):
            raise ValueError("execution authority lost")

    return ScaleControlAdapter(
        action["id"], action["target_service"], baseline, deadline, authorize
    )


async def execute_remediation(
    action_id: str,
    worker_name: str,
    *,
    service: RemediationService = remediation_service,
    gateway: RemediationGateway = _gateway,
) -> str:
    """Claim once, apply every gateway event in order, and return final status."""
    validate_remediation_adapter()
    action = await service.get_action(action_id)
    if RemediationMode(config.remediation_mode) is RemediationMode.OFF and action["status"] in {
        "proposed",
        "approved",
    }:
        disabled = await service.disable_before_execution(action_id)
        return "disabled" if disabled else "ignored"

    claim_token = f"{worker_name[:218]}:{uuid4().hex}"
    claim = await service.repository.claim_execution(
        action_id,
        claim_token,
        lease_seconds=config.remediation_worker_lease_seconds,
    )
    if claim in {"busy", "ignored"}:
        return claim
    if claim == "failed":
        return "failed"

    action = await service.get_action(action_id)
    try:
        intent = parse_action_intent(action["intent_payload"])
        live = action.get("policy_reason") == LIVE_REASON
        if live != (config.remediation_adapter == LIVE_ADAPTER):
            raise ValueError("adapter changed since proposal")
        if live:
            adapter = await _control_adapter(action, service, claim_token, claim == "reconcile")
            gateway = RemediationGateway(adapter=adapter)
        if claim == "reconcile":
            prepared = PreparedAction.model_validate(action["prepared_payload"])
            if prepared.intent != intent:
                raise ValueError("prepared action does not match the authorized intent")
            if live:
                adapter.validate_prepared(prepared)
            execution = (
                ExecutionResult.model_validate(action["result_payload"])
                if action.get("result_payload") is not None
                else None
            )
            events = gateway.reconcile(prepared, execution=execution)
        else:
            events = gateway.run(intent)
    except (ValueError, TypeError, KeyError, IndexError):
        await service.apply_gateway_event(
            action_id,
            GatewayEvent(
                status="failed",
                error="invalid durable action payload; manual review required",
                requires_manual_review=claim == "reconcile",
            ),
            claim_token=claim_token,
        )
        return "failed"

    if claim not in {"execute", "reconcile"}:
        return "ignored"
    action_type = intent.action_type.value
    REMEDIATION_IN_FLIGHT.labels(action_type=action_type).inc()
    final_status = "executing"
    try:
        async for event in events:
            await service.apply_gateway_event(action_id, event, claim_token=claim_token)
            final_status = event.status.value
            REMEDIATION_ACTION_EVENTS.labels(
                action_type=action_type,
                status=final_status,
            ).inc()
        return final_status
    finally:
        REMEDIATION_IN_FLIGHT.labels(action_type=action_type).dec()


def _run_async(coroutine):
    global _worker_loop
    if _worker_loop is None or _worker_loop.is_closed():
        _worker_loop = asyncio.new_event_loop()
    return _worker_loop.run_until_complete(coroutine)


@celery_app.task(
    bind=True,
    name="app.tasks.remediation.run_remediation",
    acks_late=True,
    reject_on_worker_lost=True,
)
def run_remediation(self: Task, action_id: str) -> str:
    worker_name = str(self.request.hostname or "remediation-worker")
    try:
        result = _run_async(execute_remediation(action_id, worker_name))
    except Exception as exc:
        raise self.retry(
            exc=exc,
            countdown=min(config.remediation_worker_lease_seconds, 300),
        ) from exc
    if result == "busy":
        raise self.retry(countdown=config.remediation_worker_lease_seconds)
    return result
