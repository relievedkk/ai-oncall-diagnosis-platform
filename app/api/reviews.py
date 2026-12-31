"""Incident review history and aggregated quality, restricted to visible jobs."""

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy import select

from app.core.data_safety import redact_sensitive
from app.db.models import DiagnosisJob, IncidentReview
from app.db.session import database_manager
from app.services.diagnosis_insights import insights, review_list
from app.services.diagnosis_workspace import require_job_access
from app.services.incident_reviews import (
    TERMINAL,
    ReviewBody,
    ReviewCommand,
    ReviewConflict,
    append_revision,
    capture,
    review_history,
)


class _ReviewRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def endpoint(request: Request):
            try:
                response = await handle(request)
            except RequestValidationError:
                raise HTTPException(422, "复盘参数无效，请核对填写内容、版本和日期") from None
            response.headers["Cache-Control"] = "no-store"
            return response

        return endpoint


router = APIRouter(route_class=_ReviewRoute)
Days = Annotated[int, Query(ge=1, le=90)]
Service = Annotated[str, Query(max_length=255, pattern=r"^[^\x00]*$")]


def writer(request):
    human = getattr(request.state, "principal", None)
    if (
        getattr(request.state, "auth_kind", None) == "session"
        and human
        and human.role in {"operator", "admin"}
    ):
        return human
    return None


async def consistent_reads(session):
    if session.get_bind().dialect.name == "postgresql":
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})


@router.get("/aiops/insights")
async def diagnosis_insights(request: Request, days: Days = 30, service: Service = ""):
    async with database_manager.session_factory() as session:
        return await insights(session, request, days, service.strip())


@router.get("/aiops/reviews")
async def reviews(
    request: Request,
    days: Days = 30,
    service: Service = "",
    state: Literal[
        "all", "pending", "draft", "published", "scored", "wrong", "missed", "unpublished"
    ] = "all",
    limit: int = Query(default=15, ge=1, le=50),
    offset: int = Query(default=0, ge=0, le=100000),
):
    async with database_manager.session_factory() as session:
        await consistent_reads(session)
        return await review_list(session, request, days, service.strip(), state, limit, offset)


@router.get("/aiops/jobs/{diagnosis_id}/review")
async def review_detail(
    request: Request,
    diagnosis_id: str,
    version: int | None = Query(default=None, ge=1, le=2147483647),
    before: int | None = Query(default=None, ge=1, le=2147483647),
):
    async with database_manager.session_factory() as session:
        await consistent_reads(session)
        job = await session.get(DiagnosisJob, diagnosis_id)
        require_job_access(request, job)
        table = IncidentReview
        history = review_history(diagnosis_id)
        head = await session.scalar(history.limit(1))
        selected = await session.get(table, (diagnosis_id, version)) if version else head
        if version and not selected:
            raise HTTPException(404, "未找到该复盘版本")
        revisions = history.with_only_columns(
            table.version,
            table.actor_name,
            table.created_at,
            table.published,
            table.attempt,
        )
        if before:
            revisions = revisions.where(table.version < before)
        versions = (await session.execute(revisions.limit(20))).mappings().all()
        published = await session.scalar(
            select(table.version)
            .where(
                table.diagnosis_id == diagnosis_id,
                table.attempt == job.attempt_count,
                table.published.is_(True),
            )
            .order_by(table.version.desc())
            .limit(1)
        )
        if not version and selected and selected.attempt != job.attempt_count:
            selected = None
        snapshot = selected.snapshot if selected else None
        if not snapshot and (not selected or selected.attempt == job.attempt_count):
            snapshot = await capture(session, job)
        return redact_sensitive(
            {
                "id": diagnosis_id,
                "status": job.status,
                "attempt": job.attempt_count,
                "version": head.version if head else 0,
                "published_version": published,
                "selected": selected.version if selected else None,
                "selected_at": selected.created_at if selected else None,
                "actor": selected.actor_name if selected else None,
                "published": bool(selected and selected.published),
                "can_edit": bool(writer(request) and job.status in TERMINAL and not version),
                "content": selected.content if selected else ReviewBody().model_dump(),
                "snapshot": snapshot,
                "versions": [dict(row) for row in versions],
            }
        )


@router.post("/aiops/jobs/{diagnosis_id}/review", status_code=201)
async def submit_review(request: Request, diagnosis_id: str, command: ReviewCommand):
    user = writer(request)
    if not user:
        raise HTTPException(403, "请使用值班员或管理员会话")
    async with database_manager.session_factory.begin() as session:
        job = await session.get(DiagnosisJob, diagnosis_id, with_for_update=True)
        require_job_access(request, job)
        try:
            await append_revision(session, job, user, command)
        except ReviewConflict as exc:
            raise HTTPException(409, "诊断轮次或复盘版本已变化，重新核对后再保存") from exc
    return {"version": command.version + 1, "published": command.publish}
