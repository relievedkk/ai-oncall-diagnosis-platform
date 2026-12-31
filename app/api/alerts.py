"""Alertmanager webhook and diagnosis job APIs."""

from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status

from app.config import config
from app.core.credentials import secrets_equal
from app.core.data_safety import redact_sensitive
from app.core.operation_trace import traceparent
from app.models.alerts import AlertmanagerWebhook
from app.services.alert_diagnosis_service import alert_diagnosis_service
from app.services.diagnosis_workspace import (
    AlertStatus,
    Period,
    Review,
    Trigger,
    list_visible_jobs,
    require_job_access,
)

router = APIRouter()


def _verify_alertmanager_token(authorization: str | None) -> None:
    expected = config.alertmanager_webhook_token
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Alertmanager webhook authentication is not configured",
        )
    supplied = authorization or ""
    prefix = "Bearer "
    if not supplied.startswith(prefix) or not secrets_equal(supplied[len(prefix) :], expected):
        raise HTTPException(status_code=401, detail="Invalid Alertmanager webhook token")


@router.post("/alerts/webhook", status_code=status.HTTP_202_ACCEPTED)
async def alertmanager_webhook(
    payload: AlertmanagerWebhook,
    authorization: str | None = Header(default=None),
):
    _verify_alertmanager_token(authorization)
    diagnosis_ids = await alert_diagnosis_service.handle_webhook(payload)
    return {
        "accepted": True,
        "received_alerts": len(payload.alerts),
        "diagnosis_ids": diagnosis_ids,
    }


@router.get("/aiops/jobs")
async def list_aiops_jobs(
    request: Request,
    response: Response,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=100_000),
):
    response.headers["Cache-Control"] = "no-store"
    return await list_visible_jobs(
        request, alert_diagnosis_service.repository, limit=limit, offset=offset, legacy=True
    )


@router.get("/aiops/workspace")
async def diagnosis_workspace(
    request: Request,
    response: Response,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=100_000),
    q: str = Query(default="", max_length=255, pattern=r"^[^\x00]*$"),
    status: str = Query(default="", max_length=128),
    severity: str = Query(default="", max_length=64, pattern=r"^[^\x00]*$"),
    trigger: Trigger = "",
    period: Period = "",
    review: Review = "",
    alert_status: AlertStatus = "",
    activity: bool = False,
):
    """分页检索可见诊断，状态计数保留切换筛选前的分布。"""
    response.headers["Cache-Control"] = "no-store"
    return await list_visible_jobs(
        request,
        alert_diagnosis_service.repository,
        limit=limit,
        offset=offset,
        q=q,
        status=status,
        severity=severity,
        trigger=trigger,
        period=period,
        review=review,
        alert_status=alert_status,
        activity=activity,
    )


@router.get("/aiops/jobs/{diagnosis_id}")
async def get_aiops_job(diagnosis_id: str, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    job = await alert_diagnosis_service.repository.get_job(diagnosis_id)
    require_job_access(request, job)
    response.headers["traceparent"] = traceparent(diagnosis_id, "ingest")
    # The in-memory repository and historical jobs can predate structured reports.
    return redact_sensitive(
        {"diagnosis_result": None, "evidence": [], "steps": [], "report": "", **job}
    )


@router.get("/alerts/webhook", include_in_schema=False)
async def alertmanager_webhook_probe():
    return Response(status_code=405)
