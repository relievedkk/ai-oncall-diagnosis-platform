"""Append-only operator handoffs. They never mutate the diagnosis or its execution lease."""

import unicodedata
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.data_safety import redact_sensitive
from app.db.models import DiagnosisHandoffEvent as Event
from app.services.auth_service import SessionPrincipal

PAGE_SIZE = 50
WRITE_ROLES = {"admin", "operator"}


class HandoffCommand(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: int = Field(ge=0, lt=2_147_483_647)
    action: Literal["claim", "release", "follow", "review", "note"]
    note: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def validate_note(self) -> Self:
        if self.action != "note":
            if self.note is not None:
                raise ValueError("Only note actions accept text")
            return self
        text = (self.note or "").strip()
        if not text or any(
            unicodedata.category(char) in {"Cc", "Cs"} and char not in "\n\r\t" for char in text
        ):
            raise ValueError("Invalid note")
        self.note = redact_sensitive(text)
        if len(self.note) > 1000:
            raise ValueError("Redacted note is too long")
        return self


class HandoffConflict(Exception):
    """The supplied version or requested transition is no longer current."""


def allowed_actions(user: SessionPrincipal | None, latest: Event | None) -> list[str]:
    if user is None or user.role not in WRITE_ROLES:
        return []
    if latest is None or latest.assignee_id is None:
        return ["claim", "note"]
    if latest.assignee_id != user.user_id:
        return ["release", "note"] if user.role == "admin" else ["note"]
    actions = ["release", "note"]
    if latest.status != "following":
        actions.append("follow")
    if latest.status != "reviewed":
        actions.append("review")
    return actions


def _history(diagnosis_id: str):
    return select(Event).where(Event.diagnosis_id == diagnosis_id).order_by(Event.version.desc())


async def append_handoff(
    session: AsyncSession,
    diagnosis_id: str,
    user: SessionPrincipal,
    command: HandoffCommand,
) -> None:
    if user.role not in WRITE_ROLES:
        raise PermissionError("仅值班员或管理员可操作值班交接")
    latest = await session.scalar(_history(diagnosis_id).limit(1))
    if command.version != (latest.version if latest else 0):
        raise HandoffConflict
    if command.action not in allowed_actions(user, latest):
        if command.action == "claim" or (latest and latest.assignee_id == user.user_id):
            raise HandoffConflict
        raise PermissionError("仅负责人可操作，管理员可代为释放")

    assignee_id = latest.assignee_id if latest else None
    assignee_name = latest.assignee_name if latest else None
    status = latest.status if latest else "pending"
    if command.action == "claim":
        assignee_id, assignee_name = user.user_id, user.display_name
    elif command.action == "release":
        assignee_id, assignee_name = None, None
    elif command.action == "follow":
        status = "following"
    elif command.action == "review":
        status = "reviewed"

    # The composite key is the compare-and-swap boundary, including concurrent first claims.
    statement = (
        insert(Event)
        .values(
            diagnosis_id=diagnosis_id,
            version=command.version + 1,
            actor_id=user.user_id,
            actor_name=user.display_name,
            action=command.action,
            note=command.note,
            assignee_id=assignee_id,
            assignee_name=assignee_name,
            status=status,
        )
        .on_conflict_do_nothing(index_elements=[Event.diagnosis_id, Event.version])
        .returning(Event.version)
    )
    if await session.scalar(statement) is None:
        raise HandoffConflict


def _event(event: Event) -> dict:
    return {
        "version": event.version,
        "action": event.action,
        "actor_id": event.actor_id,
        "actor_name": event.actor_name,
        "note": event.note,
        "created_at": event.created_at,
        "status": event.status,
        "assignee_id": event.assignee_id,
        "assignee_name": event.assignee_name,
    }


async def read_handoff(
    session: AsyncSession,
    diagnosis_id: str,
    user: SessionPrincipal | None,
    before_version: int | None = None,
) -> dict:
    history = _history(diagnosis_id)
    latest = await session.scalar(history.limit(1))
    version = latest.version if latest else 0
    # Pin the history to the same revision as the header, including during pagination.
    ceiling = version if before_version is None else min(version, before_version - 1)
    events = await session.scalars(history.where(Event.version <= ceiling).limit(PAGE_SIZE))
    return {
        "diagnosis_id": diagnosis_id,
        "version": version,
        "status": latest.status if latest else "pending",
        "assignee_id": latest.assignee_id if latest else None,
        "assignee_name": latest.assignee_name if latest else None,
        "updated_at": latest.created_at if latest else None,
        "allowed_actions": allowed_actions(user, latest),
        "events": [_event(event) for event in events],
    }
