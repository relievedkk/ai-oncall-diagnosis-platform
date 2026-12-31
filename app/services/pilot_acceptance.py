"""Read-only, repeatable acceptance checks. Never enable a route or grant a release."""

from collections import Counter
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import and_, case, func, select

from app.db.models import DiagnosisJob as Job, IncidentReview as Review, OutboxEvent as Event
from app.evaluation import field
from app.services import field_cases as cases
from app.services.incident_reviews import TERMINAL, latest_version


async def source_status(session, route, now, days):
    """Aggregate by the current catalog revision. Avoid one query per service or job."""
    cutoff = now - timedelta(days=days)
    revision = route.binding.revision
    window = Job.created_at >= cutoff
    scoped = and_(window, Job.ingest_revision == revision)
    other = (~window) | Job.ingest_revision.is_distinct_from(revision)
    done = and_(Job.status == "completed", Job.completed_at.is_not(None), Job.attempt_count > 0)
    recovered = and_(Job.alert_status == "resolved", Job.resolved_at.is_not(None))
    published = (
        select(Event.id)
        .where(
            Event.diagnosis_id == Job.diagnosis_id,
            Event.event_type == "diagnosis.requested",
            Event.status == "published",
            Event.published_at.is_not(None),
        )
        .correlate(Job)
        .exists()
    )
    reviewed = and_(Review.published.is_(True), Job.status.in_(TERMINAL))
    observed = and_(
        reviewed,
        Review.snapshot["evidence_counts"]["observed"].as_integer() > 0,
        Review.snapshot["evidence_counts"]["demo"].as_integer() == 0,
    )
    pending = Job.status.in_(("queued", "retrying", "running"))
    # Broker delivery and the publisher's acknowledgement are separate transactions.
    # Count affected jobs only once, even when multiple deliveries remain outstanding.
    unconfirmed = Job.diagnosis_id.in_(
        select(Event.diagnosis_id).where(
            Event.status.in_(("pending", "publishing")),
            Event.event_type.in_(
                (
                    "diagnosis.requested",
                    "diagnosis.retry",
                    "diagnosis.recovered",
                    "diagnosis.dead_lettered",
                )
            ),
        )
    )
    # A revision identifies the entire source. Also check this particular service binding.
    mapped = func.coalesce(
        and_(
            Job.event_key.regexp_match(r"^source-[0-9a-f]{64}$"),
            Job.alert_payload["catalog_binding"].as_string()
            == case(route.binding.mappings, value=Job.service),
        ),
        False,
    )

    def count(condition):
        return func.count().filter(scoped, condition)

    query = (
        select(
            Job.service,
            func.count().filter(scoped).label("jobs"),
            func.count()
            .filter(window, Job.ingest_revision.is_distinct_from(revision))
            .label("older_revision"),
            func.count().filter(other, Job.alert_status == "firing").label("prior_active"),
            func.count().filter(other, pending).label("prior_pending"),
            func.count().filter(unconfirmed).label("delivery_backlog"),
            func.coalesce(func.sum(Job.notification_count).filter(scoped), 0).label(
                "notifications"
            ),
            count(Job.notification_count > 1).label("repeated"),
            count(recovered).label("resolved"),
            count(published).label("published"),
            count(done).label("completed"),
            count(pending).label("pending"),
            count(Job.status.in_(("failed", "interrupted", "dead_lettered"))).label("failed"),
            count(reviewed).label("reviewed"),
            count(observed).label("observed"),
            count(Job.alert_status == "firing").label("active"),
            count(~mapped).label("unbound"),
            count(and_(mapped, published, ~unconfirmed, done, recovered, observed)).label(
                "verified"
            ),
            func.max(func.coalesce(Job.last_notified_at, Job.created_at))
            .filter(scoped)
            .label("last"),
        )
        .outerjoin(
            Review,
            and_(Review.diagnosis_id == Job.diagnosis_id, Review.version == latest_version()),
        )
        .where(
            Job.ingest_source == route.binding.name,
            Job.trigger == "alertmanager",
            Job.ingest_environment == route.binding.environment,
            Job.created_at <= now,
            window | (Job.alert_status == "firing") | pending | unconfirmed,
        )
        .group_by(Job.service)
    )
    values = {r["service"]: dict(r) for r in (await session.execute(query)).mappings()}
    results = []
    for service in route.services:
        name = service["name"]
        rec = values.pop(name, None)
        counts = {
            key: int(rec[key]) if rec else 0
            for key in (
                "jobs",
                "older_revision",
                "prior_active",
                "prior_pending",
                "delivery_backlog",
                "notifications",
                "repeated",
                "resolved",
                "published",
                "completed",
                "pending",
                "failed",
                "reviewed",
                "observed",
                "active",
                "unbound",
                "verified",
            )
        }
        reasons = []
        if route.issues:
            reasons.append("接收配置尚未就绪")
        if route.spec.mode != "live":
            reasons.append("当前模式不接收新告警任务")
        reasons.extend(service["warnings"])
        if not counts["jobs"]:
            reasons.append("当前配置尚无新建周期")
        elif not counts["verified"]:
            reasons.append("缺少同一周期的发布、诊断完成、恢复及含有效观测的已发布复盘")
        if counts["unbound"]:
            reasons.append("存在缺少接收器标识或服务映射不一致的任务")
        if counts["active"]:
            reasons.append("当前版本存在尚未恢复的周期")
        if counts["failed"]:
            reasons.append("待核查失败、中断或死信")
        if counts["pending"] or counts["prior_pending"]:
            reasons.append("仍有排队、重试或运行中的任务")
        if counts["delivery_backlog"]:
            reasons.append("仍有诊断消息等待发布确认，请核对发布器和队列")
        if counts["prior_active"]:
            reasons.append("窗口前或旧目录仍有未恢复周期")
        results.append(
            {
                "service": name,
                **counts,
                "last": rec["last"] if rec else None,
                "reasons": reasons,
                "ready": not reasons,
            }
        )
    return {
        "schema": "oncall.source.acceptance.v1",
        "as_of": now,
        "days": days,
        "source": route.binding.name,
        "environment": route.spec.environment,
        "mode": route.spec.mode,
        "revision": revision,
        "removed_services": len(values),
        "ready": bool(results) and not values and all(r["ready"] for r in results),
        "services": results,
    }


async def batch_status(session, batch, route, run, now):
    """Re-check current publications and decisions without changing the frozen files."""
    roster = batch.roster.get("cases", {})
    if not 0 < len(roster) <= field.MAX_CASES:
        raise HTTPException(409, "批次清单不完整，请重新冻结")
    index = {entry["id"]: (case_id, entry) for case_id, entry in roster.items()}
    if len(index) != len(roster):
        raise HTTPException(409, "批次存在重复任务")
    rows = (
        await session.execute(cases.current_rows().where(Job.diagnosis_id.in_(list(index))))
    ).all()
    # Verify file binding even if the corresponding operational jobs have expired.
    files = batch.files
    reference = field.compare(
        files["questions"], files["answers"], files["baseline"], field.template(files["questions"])
    )
    if (
        reference["batch_id"] != batch.id
        or reference["environment"] != batch.environment
        or reference["baseline"] != batch.summary
        or {item["case_id"] for item in reference["cases"]} != roster.keys()
    ):
        raise HTTPException(409, "冻结文件和批次信息不一致")
    truth = {item["case_id"]: item["finding"] for item in files["answers"]["cases"]}
    reasons = []
    prod = batch.environment == "production" and batch.source.startswith("production-")
    if not prod:
        reasons.append("仅生产来源可以参加企业验收")
    if (
        not route
        or route.issues
        or route.spec.mode != "live"
        or route.spec.environment != batch.environment
    ):
        reasons.append("来源已移除、暂停或接入配置未就绪")
    stale = len(index) - len(rows)
    current = []
    drift = unauthorized = missing_binding = 0
    for row in rows:
        case_id, entry = index[row.diagnosis_id]
        if (
            not cases.eligible(row)
            or row.ingest_source != batch.source
            or row.ingest_environment != batch.environment
            or entry["attempt"] != row.attempt_count
            or entry["review"] != row.review_version
            or entry["decision"] != row.version
            or entry["revision"] != row.ingest_revision
            or cases._case_id(row.diagnosis_id) != case_id
            or (batch.service and row.service != batch.service)
            or truth[case_id] != row.finding
        ):
            stale += 1
            continue
        if not cases.bound_receiver(row):
            missing_binding += 1
            continue
        if route and row.service not in route.spec.services:
            unauthorized += 1
        if route and (
            row.ingest_revision != route.binding.revision
            or row.binding != route.binding.mappings.get(row.service)
        ):
            drift += 1
        current.append(row)
    counts = Counter(r.incident_key for r in current)
    duplicate = sum(n > 1 for n in counts.values())
    confirmed = [r for r in current if r.finding == "confirmed" and counts[r.incident_key] == 1]
    actual = len(confirmed) if prod else 0
    observed = sum(bool(row.observed) for row in confirmed) if prod else 0
    if stale:
        reasons.append("任务已删除或轮次、复盘、复核决定已变化，请重新冻结")
    if unauthorized:
        reasons.append("原服务已超出来源授权")
    if missing_binding:
        reasons.append("缺少独立接收器的事件标识或采集映射")
    if drift:
        reasons.append("存在旧目录版本，需另行核对变更并使用当前版本样本")
    if duplicate:
        reasons.append("入选样本存在重复故障编号")
    if actual < field.MIN_CONFIRMED:
        reasons.append("独立确认的生产事故不足 30 例")
    elif observed < field.MIN_CONFIRMED:
        reasons.append("已确认事故中含有效观测的生产样本不足 30 例")
    quality = reference["baseline"]
    release = None
    if run:
        result = run.result
        if (
            run.batch_id != batch.id
            or run.digest != result["candidate_digest"]
            or any(
                result[key] != reference[key]
                for key in (
                    "batch_id",
                    "environment",
                    "answers_digest",
                    "questions_digest",
                    "baseline",
                )
            )
        ):
            raise HTTPException(409, "候选结果与批次不匹配")
        quality = result["candidate"]
        release = run.release
    if quality["gate"]["state"] != "pass":
        reasons.append("该版本未通过评测质量门槛")
    return {
        "schema": "oncall.field.acceptance.v1",
        "as_of": now,
        "batch_id": batch.id,
        "environment": batch.environment,
        "source": batch.source,
        "service": batch.service,
        "release": release,
        "roster_digest": batch.digest,
        "questions_digest": reference["questions_digest"],
        "answers_digest": reference["answers_digest"],
        "candidate_digest": run.digest if run else None,
        "total": len(index),
        "production_confirmed": actual,
        "production_observed": observed,
        "observations_needed": max(0, field.MIN_CONFIRMED - observed),
        "minimum": field.MIN_CONFIRMED,
        "remaining": max(0, field.MIN_CONFIRMED - actual),
        "stale": stale,
        "unauthorized": unauthorized,
        "changed_revision": drift,
        "missing_binding": missing_binding,
        "duplicate_groups": duplicate,
        "without_observations": sum(not row.observed for row in confirmed),
        "quality": quality,
        "reasons": reasons,
        "ready": not reasons,
    }
