"""Admin-only public data monitor APIs."""

from fastapi import APIRouter, HTTPException, Request

from app.api.reviews import writer
from app.services.public_data_monitor import _load_registry, public_data_monitor

router = APIRouter(prefix="/public-data")


def _admin(request: Request):
    user = writer(request)
    if not user or user.role != "admin":
        raise HTTPException(403, "需要管理员浏览器会话")
    return user


@router.get("/status")
async def status(request: Request):
    _admin(request)
    try:
        return public_data_monitor.snapshot(registry=_load_registry())
    except (OSError, ValueError, TypeError) as exc:
        raise HTTPException(503, f"公开数据源注册表不可用: {str(exc)[:160]}") from None


@router.get("/sources")
async def sources(request: Request):
    _admin(request)
    try:
        registry = _load_registry()
        return {
            "schema": registry.schema,
            "sources": [source.model_dump(mode="json", by_alias=True) for source in registry.sources],
        }
    except (OSError, ValueError, TypeError) as exc:
        raise HTTPException(503, f"公开数据源注册表不可用: {str(exc)[:160]}") from None


@router.post("/check")
async def check(request: Request):
    _admin(request)
    try:
        return await public_data_monitor.check_now()
    except (OSError, ValueError, TypeError) as exc:
        raise HTTPException(503, f"公开数据检测失败: {str(exc)[:160]}") from None
