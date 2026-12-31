"""Liveness and dependency-aware readiness endpoints."""

import asyncio
import os
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from loguru import logger

from app.config import config
from app.core.maintenance import pod_draining
from app.core.milvus_client import milvus_manager
from app.db.session import database_manager
from app.services.queue_observer import queue_observer
from app.services.public_data_monitor import public_data_monitor

router = APIRouter()


@router.get("/live")
async def liveness() -> dict[str, str]:
    """Report that the API process is alive without probing dependencies."""
    result = {"status": "alive", "service": config.app_name, "version": config.app_version}
    if os.environ.get("ONCALL_OPERATIONS_RUN_ID"):
        result["operations_run_id"] = os.environ["ONCALL_OPERATIONS_RUN_ID"]
    return result


async def _probe(name, check):
    try:
        return await asyncio.wait_for(check, config.readiness_timeout_seconds)
    except Exception as exc:
        logger.warning("{} 就绪探针失败: {}", name, type(exc).__name__)
        return None


async def _readiness_response() -> JSONResponse:
    health_data: dict[str, Any] = {
        "service": config.app_name,
        "version": config.app_version,
    }

    if pod_draining():
        return JSONResponse(
            {"code": 503, "message": "实例正在排空", "data": {**health_data, "status": "draining"}},
            status_code=503,
            headers={"Retry-After": "5"},
        )

    milvus_healthy, postgres_healthy, observed = await asyncio.gather(
        _probe("Milvus", asyncio.to_thread(milvus_manager.health_check)),
        _probe("PostgreSQL", database_manager.health_check()),
        _probe("RabbitMQ", queue_observer.rabbitmq_queues()),
    )
    health_data["milvus"] = {
        "status": "connected" if milvus_healthy else "disconnected",
    }

    health_data["postgresql"] = {
        "status": "connected" if postgres_healthy else "disconnected",
    }

    rabbitmq_healthy = isinstance(observed, dict)
    queues = observed if rabbitmq_healthy else {}
    health_data["rabbitmq"] = {
        "status": "authenticated" if rabbitmq_healthy else "disconnected",
        "queues": queues,
    }

    workers_healthy = all(
        queues.get(name, {}).get("consumers", 0) > 0
        for name in (config.celery_critical_queue, config.celery_default_queue)
    )
    health_data["diagnosis_workers"] = {"status": "available" if workers_healthy else "unavailable"}
    public_snapshot = public_data_monitor.snapshot()
    health_data["public_data_monitor"] = {
        "status": "running" if public_data_monitor.running else "stopped",
        "checked_sources": public_snapshot["checked_sources"],
        "ok_sources": public_snapshot["ok_sources"],
        "active_incidents": public_snapshot["active_incidents"],
        "production_eligible": False,
    }
    ready = (
        milvus_healthy
        and postgres_healthy
        and rabbitmq_healthy
        and workers_healthy
        and not pod_draining()
    )
    status_code = 200 if ready else 503
    health_data["status"] = "ready" if ready else "not_ready"
    return JSONResponse(
        status_code=status_code,
        content={
            "code": status_code,
            "message": "服务已就绪" if ready else "依赖服务未就绪",
            "data": health_data,
        },
    )


@router.get("/ready")
async def readiness() -> JSONResponse:
    """Probe PostgreSQL, Milvus and authenticated RabbitMQ management access."""
    return await _readiness_response()


@router.get("/health")
async def health_check() -> JSONResponse:
    """Backward-compatible alias for the readiness endpoint."""
    return await _readiness_response()
