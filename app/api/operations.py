"""Permission-scoped operational views and versioned silence decisions."""

from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from app.api.reviews import Days, Service, consistent_reads, writer
from app.core.operation_trace import aware, traceparent
from app.db.models import DiagnosisJob
from app.db.session import database_manager
from app.services.diagnosis_trace import workflow_trace
from app.services.diagnosis_workspace import diagnosis_actor, require_job_access
from app.services.incident_groups import SilenceDecision, decision, history, incidents, silence
from app.services.reliability import availability, service_objectives
from app.services.service_catalog import service_catalog


class OperationsRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def endpoint(request):
            try:
                result = await handle(request)
            except RequestValidationError:
                raise HTTPException(422, "请检查规则、版本、时长或查询范围") from None
            result.headers["Cache-Control"] = "no-store"
            return result

        return endpoint


router = APIRouter(prefix="/aiops", route_class=OperationsRoute)


@router.get("/incidents")
async def alert_groups(
    request: Request,
    hours: int = Query(24, ge=1, le=720),
    window: int = Query(15, ge=1, le=120),
    view: Literal["active", "resolved", "muted", "all"] = "active",
    q: str = Query("", max_length=100, pattern=r"^[^\x00]*$"),
    offset: int = Query(0, ge=0, le=5000),
    limit: int = Query(30, ge=1, le=100),
):
    async with database_manager.session_factory() as session:
        result = await incidents(
            session,
            diagnosis_actor(request),
            datetime.now(UTC),
            hours,
            window,
            view,
            q,
            offset,
            limit,
        )
        return dict(result, can_write=bool(writer(request)))


@router.get("/jobs/{diagnosis_id}/silence")
async def silence_history(request: Request, diagnosis_id: str):
    async with database_manager.session_factory() as session:
        job = await session.get(DiagnosisJob, diagnosis_id)
        require_job_access(request, job)
        now = datetime.now(UTC)
        rows = await session.scalars(history(job).limit(50))
        return {
            "items": [
                {**decision(row, now), "active": index == 0 and aware(row.expires_at) > now}
                for index, row in enumerate(rows)
            ]
        }


@router.post("/jobs/{diagnosis_id}/silence")
async def change_silence(request: Request, diagnosis_id: str, payload: SilenceDecision):
    user = writer(request)
    if not user:
        raise HTTPException(403, "仅值班员或管理员可变更静默")
    async with database_manager.session_factory.begin() as session:
        job = await session.get(DiagnosisJob, diagnosis_id, with_for_update=True)
        require_job_access(request, job)
        return await silence(session, job, user, payload, datetime.now(UTC))


@router.get("/jobs/{diagnosis_id}/trace")
async def trace(request: Request, diagnosis_id: str, response: Response):
    async with database_manager.session_factory() as session:
        await consistent_reads(session)
        job = await session.get(DiagnosisJob, diagnosis_id)
        require_job_access(request, job)
        response.headers["traceparent"] = traceparent(diagnosis_id, "ingest")
        return await workflow_trace(session, job, diagnosis_actor(request)[2] is None)


@router.get("/slo")
async def objectives(request: Request, days: Days = 30, service: Service = ""):
    async with database_manager.session_factory() as session:
        return await service_objectives(
            session, diagnosis_actor(request), datetime.now(UTC), days, service
        )


@router.get("/availability")
async def http_availability(request: Request, service: Service, days: Days = 30):
    scope = diagnosis_actor(request)[2]
    entry = service_catalog.list_services().get(service, {})
    if (scope is not None and service not in scope) or not entry.get("slo", {}).get("availability"):
        raise HTTPException(404, "服务未配置 HTTP 目标")
    return await availability(service, entry, days)
