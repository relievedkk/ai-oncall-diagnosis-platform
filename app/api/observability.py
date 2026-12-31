"""Catalog-scoped read models for the monitoring workspace."""

from fastapi import APIRouter, HTTPException, Query, Request, Response
from sqlalchemy import func, select

from app.core.data_safety import redact_sensitive
from app.db.models import DiagnosisJob as Job
from app.db.session import database_manager
from app.services.diagnosis_workspace import _visibility_condition, diagnosis_actor
from app.services.observability import read_metrics
from app.services.organization import allowed_services
from app.services.service_catalog import service_catalog

router = APIRouter(prefix="/observability")


def _visible_services(request, response):
    response.headers["Cache-Control"] = "no-store"
    actor = diagnosis_actor(request)
    scope = allowed_services(request)
    if not service_catalog.available:
        raise HTTPException(503, "服务目录不可用，请检查服务配置")
    catalog = {
        name: entry
        for name, entry in service_catalog.list_services().items()
        if scope is None or name in scope
    }
    filters = (
        _visibility_condition(actor),
        Job.trigger == "alertmanager",
        Job.alert_status == "firing",
        Job.resolved_at.is_(None),
    )
    return catalog, filters


@router.get("/services")
async def inventory(request: Request, response: Response):
    catalog, filters = _visible_services(request, response)
    if not catalog:
        return {"services": []}
    query = (
        select(
            Job.service, func.count(), func.count().filter(func.lower(Job.severity) == "critical")
        )
        .where(*filters, Job.service.in_(catalog))
        .group_by(Job.service)
    )
    async with database_manager.session_factory() as session:
        counts = {name: (n, c) for name, n, c in await session.execute(query)}

    items = []
    for name, entry in catalog.items():
        active, critical = counts.get(name, (0, 0))
        items.append(
            {
                "name": name,
                "display_name": entry.get("display_name", name),
                "owner": entry.get("owner"),
                "depends_on": [dep for dep in entry.get("depends_on", []) if dep in catalog],
                "components": entry.get("components", []),
                "active": active,
                "critical": critical,
            }
        )
    return {"services": redact_sensitive(items)}


@router.get("/services/{service}")
async def service_snapshot(
    service: str,
    request: Request,
    response: Response,
    minutes: int = Query(15, ge=15, le=360),
):
    if minutes not in {15, 60, 360}:
        raise HTTPException(422, "请选择 15、60 或 360 分钟")
    catalog, filters = _visible_services(request, response)
    if service not in catalog:
        raise HTTPException(404, "未找到该服务")
    entry = catalog[service]
    query = (
        select(
            Job.diagnosis_id,
            Job.alert_name,
            Job.severity,
            Job.created_at,
            Job.alert_payload["labels"]["instance"].as_string().label("instance"),
            func.count().over().label("total"),
        )
        .where(*filters, Job.service == service)
        .order_by(Job.created_at.desc(), Job.diagnosis_id.desc())
        .limit(10)
    )
    # Release the DB connection before any network I/O to Prometheus.
    async with database_manager.session_factory() as session:
        alerts = [dict(row) for row in (await session.execute(query)).mappings()]
    active = alerts[0]["total"] if alerts else 0
    for alert in alerts:
        alert.pop("total")
        if alert["instance"]:
            alert["instance"] = str(alert["instance"])[:255]
    return {
        **redact_sensitive(
            {
                "name": service,
                "job": entry.get("prometheus_job") or service,
                "logs_configured": bool(entry.get("cls")),
                "rules": entry.get("alert_rules", []),
                "runbook": entry.get("runbook", []),
                "alerts": alerts,
                "active": active,
            }
        ),
        **await read_metrics(service, entry, minutes),
    }
