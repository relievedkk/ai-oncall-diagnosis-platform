"""Scope first, retain independent decisions, and keep answer keys admin-only."""

from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import defer
from starlette.concurrency import run_in_threadpool

from app.api.business_sources import _load as load_registry
from app.api.reviews import Service, consistent_reads, writer
from app.db.models import DiagnosisJob as Job, FieldBatch as Batch, FieldRun as Run
from app.db.session import database_manager
from app.evaluation import field, public_incidents
from app.services import field_cases as cases, pilot_acceptance
from app.services.diagnosis_workspace import diagnosis_actor, require_job_access


class FieldRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def endpoint(request):
            try:
                response = await handler(request)
            except RequestValidationError:
                raise HTTPException(422, "请检查来源、批次、版本和故障编号") from None
            except field.FieldError:
                raise HTTPException(
                    422, "评测文件无效，请检查批次、摘要、样本编号和标签格式"
                ) from None
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) in {"55P03", "40001", "40P01"}:
                    raise HTTPException(409, cases.CONFLICT) from None
                raise
            response.headers["Cache-Control"] = "no-store"
            return response

        return endpoint


router = APIRouter(prefix="/aiops", route_class=FieldRoute)


def _admin(request):
    user = writer(request)
    if not user or user.role != "admin" or diagnosis_actor(request)[2] is not None:
        raise HTTPException(403, "需要管理员浏览器会话")
    return user


@router.get("/source-activity")
async def source_activity(request: Request, days: int = Query(7, ge=1, le=90)):
    _admin(request)
    since = datetime.now(UTC) - timedelta(days=days)
    query = (
        select(
            Job.ingest_source.label("source"),
            Job.ingest_environment.label("environment"),
            func.count().label("jobs"),
            func.sum(Job.notification_count).label("notifications"),
            func.count().filter(Job.alert_status == "firing").label("active"),
            func.count()
            .filter(Job.status.in_(("failed", "dead_lettered", "interrupted")))
            .label("failed"),
            func.count().filter(Job.status.in_(("queued", "retrying"))).label("backlog"),
            func.max(func.coalesce(Job.last_notified_at, Job.created_at)).label("last"),
        )
        .where(
            Job.ingest_source.is_not(None), Job.trigger == "alertmanager", Job.created_at >= since
        )
        .group_by(Job.ingest_source, Job.ingest_environment)
    )
    async with database_manager.session_factory() as session:
        return {"days": days, "items": [dict(r) for r in (await session.execute(query)).mappings()]}


@router.get("/field")
async def field_pool(
    request: Request,
    source: str = Query("", max_length=64, pattern=r"^[a-z0-9-]*$"),
    service: Service = "",
    days: int = Query(30, ge=1, le=180),
    state: cases.State = "all",
    offset: int = Query(0, ge=0, le=10000),
    limit: int = Query(20, ge=1, le=100),
):
    async with database_manager.session_factory() as session:
        await consistent_reads(session)
        return await cases.queue(
            session,
            diagnosis_actor(request),
            datetime.now(UTC),
            days,
            source,
            service.strip(),
            state,
            offset,
            limit,
        )


@router.get("/sources/{source_id}/acceptance")
async def source_check(request: Request, source_id: str, days: int = Query(7, ge=1, le=90)):
    _admin(request)
    route = (await load_registry()).get(source_id)
    if route is None:
        raise HTTPException(404, "来源未登记")
    async with database_manager.session_factory() as session:
        await consistent_reads(session)
        return await pilot_acceptance.source_status(session, route, datetime.now(UTC), days)


@router.get("/field/public/{part}")
def public_file(
    request: Request,
    part: Literal["report", "questions", "template", "reference", "predictions", "model"],
):
    _admin(request)
    return public_incidents.artifact(part)


@router.post("/field/public/compare")
async def public_compare(request: Request):
    _admin(request)
    data = await _submission(request, public_incidents.MAX_SUBMISSION)
    return await run_in_threadpool(public_incidents.evaluate, data)


@router.get("/jobs/{diagnosis_id}/adjudication")
async def view(request: Request, diagnosis_id: str):
    async with database_manager.session_factory() as session:
        await consistent_reads(session)
        job = await session.get(Job, diagnosis_id)
        require_job_access(request, job)
        return await cases.adjudication(session, job, writer(request))


@router.post("/jobs/{diagnosis_id}/adjudication", status_code=201)
async def decide(request: Request, diagnosis_id: str, body: cases.Adjudication):
    user = writer(request)
    if not user:
        raise HTTPException(403, "仅值班员或管理员可复核")
    async with database_manager.session_factory.begin() as session:
        job = await session.get(Job, diagnosis_id, with_for_update=True)
        require_job_access(request, job)
        return await cases.adjudication(session, job, user, body)


@router.post("/field/batches")
async def freeze(request: Request, body: cases.FreezeBatch):
    user = _admin(request)
    async with database_manager.session_factory.begin() as session:
        return await cases.freeze(session, diagnosis_actor(request), user, body)


def _describe(batch):
    return {
        "id": batch.id,
        "source": batch.source,
        "environment": batch.environment,
        "service": batch.service,
        "created_at": batch.created_at,
        "summary": batch.summary,
        "digest": batch.digest,
    }


@router.get("/field/batches")
async def batches(request: Request, offset: int = Query(0, ge=0, le=100000)):
    _admin(request)
    stmt = (
        select(Batch)
        .options(defer(Batch.files), defer(Batch.roster))
        .order_by(Batch.created_at.desc(), Batch.id)
        .offset(offset)
        .limit(31)
    )
    async with database_manager.session_factory() as session:
        data = list(await session.scalars(stmt))
        return {"items": [_describe(b) for b in data[:30]], "more": len(data) > 30}


async def _batch(session, batch_id):
    batch = await session.get(Batch, batch_id)
    if not batch:
        raise HTTPException(404, "评测批次不存在")
    return batch


@router.get("/field/batches/{batch_id}/acceptance")
async def batch_check(
    request: Request, batch_id: str, release: str | None = Query(None, max_length=64)
):
    _admin(request)
    registry = await load_registry()
    async with database_manager.session_factory() as session:
        await consistent_reads(session)
        batch = await _batch(session, batch_id)
        run = None
        if release is not None:
            run = await session.get(Run, (batch_id, release))
            if not run:
                raise HTTPException(404, "未找到该版本的评测")
        return await pilot_acceptance.batch_status(
            session, batch, registry.get(batch.source), run, datetime.now(UTC)
        )


@router.get("/field/batches/{batch_id}")
async def show_batch(request: Request, batch_id: str):
    _admin(request)
    async with database_manager.session_factory() as session:
        batch = await _batch(session, batch_id)
        runs = (
            await session.execute(
                select(Run.release, Run.created_at, Run.digest)
                .where(Run.batch_id == batch_id)
                .order_by(Run.created_at.desc(), Run.release)
                .limit(100)
            )
        ).mappings()
        return dict(_describe(batch), roster=batch.roster, runs=[dict(row) for row in runs])


@router.get("/field/batches/{batch_id}/files/{part}")
async def download(
    request: Request, batch_id: str, part: Literal["questions", "answers", "baseline", "template"]
):
    _admin(request)
    async with database_manager.session_factory() as session:
        batch = await _batch(session, batch_id)
        return field.template(batch.files["questions"]) if part == "template" else batch.files[part]


async def _submission(request, limit):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "请提交候选预测 JSON")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, f"候选文件不可超过 {limit // 1024} KiB")
        data.extend(chunk)
    return field.strict_loads(bytes(data))


@router.post("/field/batches/{batch_id}/runs/{release}")
async def compare(request: Request, batch_id: str, release: str):
    user = _admin(request)
    if not field.valid_label(release) or len(release) > 64:
        raise HTTPException(422, "请使用简短的版本标识")
    candidate = await _submission(request, min(field.MAX_BYTES, 2 * 1024 * 1024))
    async with database_manager.session_factory.begin() as session:
        batch = await _batch(session, batch_id)
        return await cases.compare_release(session, batch, user, release, candidate)


@router.get("/field/batches/{batch_id}/runs/{release}")
async def get_comparison(request: Request, batch_id: str, release: str):
    _admin(request)
    async with database_manager.session_factory() as session:
        run = await session.get(Run, (batch_id, release))
        if not run:
            raise HTTPException(404, "未找到该版本的评测")
        return run.result
