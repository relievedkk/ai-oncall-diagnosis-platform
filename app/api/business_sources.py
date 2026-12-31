"""Admin-only onboarding and independently authenticated Alertmanager receivers."""

import asyncio
import hashlib
import json

from fastapi import APIRouter, HTTPException, Request, Response

from app.config import config
from app.core.data_safety import redact_sensitive
from app.core.metrics import SOURCE_BATCHES
from app.models.alerts import AlertmanagerAlert, AlertmanagerWebhook
from app.services.alert_diagnosis_service import alert_diagnosis_service
from app.services.business_sources import (
    MAX_BYTES,
    Route,
    decode,
    load_sources,
    match,
    parse_webhook,
)
from app.services.service_catalog import service_catalog

router = APIRouter()
_ERROR = "来源配置或服务目录不可用，请检查挂载并执行离线预检"
_METADATA_LABELS = {
    "instance",
    "severity",
    "namespace",
    "pod",
    "region",
    "cluster",
    "node",
    "component",
}
_ANNOTATIONS = {"summary", "description"}


def _require_admin(request: Request):
    principal = getattr(request.state, "principal", None)
    if (
        getattr(request.state, "auth_kind", None) != "session"
        or getattr(principal, "role", None) != "admin"
    ):
        raise HTTPException(403, "业务接入管理需要管理员登录")


def _registry() -> dict[str, Route]:
    if not config.business_sources_path:
        return {}
    if not service_catalog.available:
        raise ValueError("unavailable catalog")
    reserved = (
        config.api_key,
        config.alertmanager_webhook_token,
        config.mcp_cls_token,
        config.dashscope_api_key,
        config.admin_password,
        config.oidc_client_secret,
        config.oidc_flow_secret,
    )
    routes = load_sources(
        config.resolve_config_path(config.business_sources_path),
        service_catalog.list_services(),
        reserved,
    )
    if not config.auth_enabled:
        for route in routes.values():
            if route.spec.mode in ("live", "drain"):
                route.issues.append("启用正式投递或排空前请开启平台认证")
    return routes


async def _load():
    # Reload mounted credentials and routing together, off the ASGI loop. Never
    # continue with a previous grant after invalidation or a failed rotation.
    try:
        return await asyncio.to_thread(_registry)
    except (ValueError, OSError, RecursionError, TypeError, RuntimeError):
        raise HTTPException(503, _ERROR) from None


async def _payload(request: Request):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "仅接受 application/json")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BYTES:
            raise HTTPException(413, "单批告警超过 1 MiB")
        body.extend(chunk)
    try:
        return parse_webhook(decode(bytes(body)))
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise HTTPException(
            422, "告警批次无效，请核对时间、状态、标签和数量，禁止截断批次"
        ) from None


def _prepared(route: Route, payload: AlertmanagerWebhook, result: dict):
    # Only bounded fields used by diagnosis may cross the source boundary.
    def clean(source: dict, allowed: set[str]):
        output = {}
        for k, v in source.items():
            if k in allowed:
                for token in route.tokens:
                    v = v.replace(token, "[REDACTED]")
                output[k] = redact_sensitive(v)[: 64 if k == "severity" else 2048]
        return output

    alerts = []
    for alert, item in zip(payload.alerts, result["items"], strict=True):
        labels = clean(alert.labels, _METADATA_LABELS)
        labels.update(service=item["service"], alertname=item["rule"])
        identity = (
            ["fingerprint", alert.fingerprint] if alert.fingerprint else ["labels", alert.labels]
        )
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        alerts.append(
            AlertmanagerAlert(
                labels=labels,
                status=alert.status,
                startsAt=alert.starts_at,
                endsAt=alert.ends_at,
                fingerprint=digest,
                annotations=clean(alert.annotations, _ANNOTATIONS),
            )
        )
    return AlertmanagerWebhook(alerts=alerts)


@router.get("/aiops/sources")
async def inventory(request: Request, response: Response):
    _require_admin(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        routes = await _load()
    except HTTPException:
        return {"configured": True, "error": _ERROR, "items": []}
    return {
        "configured": bool(routes),
        "error": None,
        "items": [route.public() for route in routes.values()],
    }


@router.post("/aiops/sources/{source_id}/preview")
async def preview(source_id: str, request: Request, response: Response):
    _require_admin(request)
    response.headers["Cache-Control"] = "no-store"
    route = (await _load()).get(source_id)
    if not route:
        raise HTTPException(404, "未登记来源")
    result = match(route, await _payload(request))
    return {**result, "ready": route.public()["ready"], "issues": route.issues}


@router.post("/alerts/sources/{source_id}", status_code=202)
async def ingest(source_id: str, request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    routes = await _load()
    route = routes.get(source_id)
    if not route or not route.authorize(request.headers.getlist("authorization")):
        # Never create a metric label from the URL, origin or sender-provided payload.
        if route is not None:
            SOURCE_BATCHES.labels(route.binding.name, route.spec.mode, "denied").inc()
        raise HTTPException(401, "业务来源未授权")

    def count(result):
        SOURCE_BATCHES.labels(route.binding.name, route.spec.mode, result).inc()

    try:
        payload = await _payload(request)
        result = match(route, payload)
        if not result["valid"]:
            raise HTTPException(422, "批次中有不匹配的服务、环境、规则或路由，请管理员执行接入预检")
        prepared = _prepared(route, payload, result)
    except HTTPException:
        count("invalid")
        raise
    except (TypeError, ValueError, OverflowError, RecursionError):
        count("invalid")
        raise HTTPException(422, "告警元数据无效") from None
    ids = []
    if route.spec.mode in {"live", "drain"}:
        try:
            ids = await alert_diagnosis_service.handle_webhook(prepared, source=route.binding)
        except Exception:
            count("unavailable")
            raise HTTPException(503, "持久化未完成，请稍后重投同一批次") from None
    count("accepted")
    return {
        "accepted": True,
        "mode": route.spec.mode,
        "received_alerts": len(payload.alerts),
        "diagnosis_ids": ids,
    }
