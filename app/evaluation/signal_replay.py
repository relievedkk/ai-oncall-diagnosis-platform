"""Replay public incident metadata through the project's ordinary Alertmanager boundary."""

from __future__ import annotations

from collections import Counter
from typing import Any

from app.config import config
from app.models.alerts import MAX_ALERTS_PER_WEBHOOK, AlertmanagerWebhook, canonical_alert_timestamp
from app.repositories.diagnosis import DiagnosisRepository, InMemoryDiagnosisRepository
from app.services.alert_diagnosis_service import AlertDiagnosisService

LEVELS = {"low": "info", "medium": "warning", "high": "critical"}


def deliveries(incident: dict[str, Any], status: str, *, alternate_time: bool = False):
    """One alert per product. Reuse product identity on later dates to test cycle isolation."""
    alerts = []
    for product in incident["products"]:
        start = incident["begin"]
        alerts.append(
            {
                "status": status,
                "fingerprint": "public-" + product,
                "labels": {
                    "alertname": "PublicCloudServiceImpact",
                    "severity": LEVELS[incident["severity"]],
                    "service": "gcp-" + product,
                    "environment": "public-replay",
                },
                "startsAt": start.replace("+00:00", "Z") if alternate_time else start,
                "endsAt": incident["end"] if status == "resolved" else "",
            }
        )
    for offset in range(0, len(alerts), MAX_ALERTS_PER_WEBHOOK):
        yield AlertmanagerWebhook.model_validate(
            {
                "receiver": "offline-replay",
                "status": status,
                "alerts": alerts[offset : offset + MAX_ALERTS_PER_WEBHOOK],
            }
        )


async def replay_history(history: dict[str, Any]) -> dict[str, Any]:
    """No network, model, SQL session or broker. Verify, never publish, outbox rows."""
    return await _run(history, InMemoryDiagnosisRepository())


async def _run(history: dict[str, Any], repository: DiagnosisRepository) -> dict[str, Any]:
    """The alternate storage path is reserved for isolated integration fixtures."""
    service = AlertDiagnosisService(repository=repository, inline_worker=False)
    records = history["incidents"]
    expected: dict[str, tuple[str, str, str]] = {}
    batches = []
    duplicate_ids = late_ids = 0
    total = sum(len(incident["products"]) for incident in records)
    if not 0 < total <= 5000:
        raise ValueError("invalid projected alert count")
    for incident in records:
        ids = []
        for batch in deliveries(incident, "firing"):
            ids.extend(await service.handle_webhook(batch))
        if len(ids) != len(incident["products"]):
            raise ValueError("an alert was dropped")
        for job_id, product in zip(ids, incident["products"], strict=True):
            if job_id in expected:
                raise ValueError("distinct periods or products merged")
            expected[job_id] = ("gcp-" + product, incident["end"], LEVELS[incident["severity"]])
        # Replay a second delivery in equivalent RFC3339 notation.
        again = []
        for batch in deliveries(incident, "firing", alternate_time=True):
            again.extend(await service.handle_webhook(batch))
        duplicate_ids += sum(a == b for a, b in zip(ids, again, strict=True))
        batches.append((incident, ids))

    # All periods are initially firing, even for recurring products. Resolve
    # older periods first to detect accidental matching by fingerprint alone.
    open_at_resolution = correct_end = 0
    for incident, ids in batches:
        for job_id in ids:
            job = await repository.get_job(job_id)
            open_at_resolution += int(bool(job and job["alert_status"] == "firing"))
        for alternate in (True, False):
            for batch in deliveries(incident, "resolved", alternate_time=alternate):
                if await service.handle_webhook(batch):
                    raise ValueError("a recovery created a diagnosis")
        late = []
        for batch in deliveries(incident, "firing"):
            late.extend(await service.handle_webhook(batch))
        late_ids += sum(a == b for a, b in zip(ids, late, strict=True))
    for job_id, (service_name, end, severity) in expected.items():
        job = await repository.get_job(job_id)
        if (
            job
            and job["alert_status"] == "resolved"
            and job["service"] == service_name
            and job["severity"] == severity
            and job["notification_count"] == 3
            and canonical_alert_timestamp(job["resolved_at"]) == end
        ):
            correct_end += 1

    events = await repository.claim_outbox("public-local-check", limit=total + 1)
    one_delivery = Counter(event["diagnosis_id"] for event in events) == Counter(expected.keys())
    correct_queue = sum(
        event["queue_name"]
        == (
            config.celery_critical_queue
            if expected[event["diagnosis_id"]][2] == "critical"
            else config.celery_default_queue
        )
        for event in events
        if event["diagnosis_id"] in expected
    )
    return {
        "incident_count": len(records),
        "active_excluded": history["active_excluded"],
        "distinct_products": len({p for row in records for p in row["products"]}),
        "cycles": total,
        "first_date": records[0]["begin"][:10],
        "last_date": records[-1]["begin"][:10],
        "deduplicated": duplicate_ids,
        "isolated_periods": open_at_resolution,
        "late_reuses": late_ids,
        "resolved": correct_end,
        "outbox": len(events),
        "correct_queue": correct_queue,
        "one_delivery_each": one_delivery,
        "passed": one_delivery
        and all(
            n == total
            for n in (duplicate_ids, open_at_resolution, late_ids, correct_end, correct_queue)
        ),
        "days": [
            {"date": r["begin"][:10], "severity": r["severity"], "products": len(r["products"])}
            for r in records
        ],
    }
