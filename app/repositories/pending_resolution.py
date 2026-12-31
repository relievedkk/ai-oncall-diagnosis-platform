"""Match early recoveries across API instances without storing webhook bodies."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert

from app.db.models import PendingAlertResolution

# Measured from receipt, not the source clock. A late firing still follows
# normal diagnosis and outbox policy, but must not appear as an active incident.
RETENTION = timedelta(hours=24)
CLEANUP_LIMIT = 256


def cycle_digest(event_key: str) -> str:
    return hashlib.sha256(("alert-period-v1:" + event_key).encode()).hexdigest()


async def lock_cycle(session, digest: str) -> None:
    """Serialize lookup, resolution and insertion even if there is no job yet.

    All identity checks use the full cycle key or digest. A collision in the
    signed advisory-lock key would only delay another transaction.
    """
    key = int.from_bytes(bytes.fromhex(digest[:16]), signed=True, byteorder="big")
    await session.execute(text("SELECT pg_advisory_xact_lock(CAST(:key AS bigint))"), {"key": key})


async def remember(session, digest: str, end: datetime) -> None:
    """First valid recovery wins. Redelivery cannot prolong an existing marker."""
    row = PendingAlertResolution
    statement = insert(row).values(
        cycle_digest=digest, resolved_at=end, expires_at=func.now() + RETENTION
    )
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[row.cycle_digest],
            set_={"resolved_at": end, "expires_at": func.now() + RETENTION},
            where=row.expires_at <= func.now(),
        )
    )


async def consume(session, digest: str) -> datetime | None:
    """Consume at most once in the transaction that persists a new firing."""
    row = PendingAlertResolution
    result = await session.execute(
        delete(row)
        .where(row.cycle_digest == digest)
        .returning(row.resolved_at, row.expires_at > func.now())
    )
    pair = result.first()
    return pair[0] if pair and pair[1] else None


async def expire(session) -> None:
    """Bound the publisher's cleanup cost and skip markers in use by intake."""
    row = PendingAlertResolution
    expired = (
        select(row.cycle_digest)
        .where(row.expires_at <= func.now())
        .order_by(row.expires_at)
        .limit(CLEANUP_LIMIT)
        .with_for_update(skip_locked=True)
    )
    await session.execute(
        delete(row)
        .where(row.cycle_digest.in_(expired))
        .execution_options(synchronize_session=False)
    )
