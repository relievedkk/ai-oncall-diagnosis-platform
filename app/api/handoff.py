"""Operator-only writes and job-scoped history for the diagnosis workspace."""

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from app.db.models import DiagnosisJob
from app.db.session import database_manager
from app.services.diagnosis_handoff import (
    HandoffCommand,
    HandoffConflict,
    append_handoff,
    read_handoff,
)
from app.services.diagnosis_workspace import require_job_access


class _HandoffRoute(APIRoute):
    """FastAPI normally echoes invalid input, which may include unredacted text."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def validate(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(
                    422, "交接参数无效，请检查版本和操作。备注限 1–1000 字符。"
                ) from None

        return validate


router = APIRouter(route_class=_HandoffRoute)


def _human(request: Request):
    if getattr(request.state, "auth_kind", None) == "session":
        return getattr(request.state, "principal", None)
    return None


@router.get("/aiops/jobs/{diagnosis_id}/handoff")
async def get_handoff(
    diagnosis_id: str,
    request: Request,
    response: Response,
    before_version: int | None = Query(default=None, ge=1, le=2_147_483_647),
):
    response.headers["Cache-Control"] = "no-store"
    async with database_manager.session_factory() as session:
        require_job_access(request, await session.get(DiagnosisJob, diagnosis_id))
        return await read_handoff(session, diagnosis_id, _human(request), before_version)


@router.post("/aiops/jobs/{diagnosis_id}/handoff")
async def post_handoff(
    diagnosis_id: str, payload: HandoffCommand, request: Request, response: Response
):
    user = _human(request)
    if user is None:
        raise HTTPException(401, "请登录后再操作值班交接")
    response.headers["Cache-Control"] = "no-store"
    async with database_manager.session_factory.begin() as session:
        require_job_access(request, await session.get(DiagnosisJob, diagnosis_id))
        try:
            await append_handoff(session, diagnosis_id, user, payload)
        except HandoffConflict as exc:
            raise HTTPException(409, "交接状态已变化，请刷新后重试") from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        return await read_handoff(session, diagnosis_id, user)
