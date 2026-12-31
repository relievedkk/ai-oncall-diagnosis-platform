"""Read-only team directory and authorization scope for a single OnCall deployment."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Self
from urllib.parse import urlsplit

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.config import config

Username = Annotated[str, Field(pattern=r"^[a-z0-9_.@-]{3,64}$")]
ServiceId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,254}$")]


class Team(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: ServiceId
    name: str = Field(min_length=1, max_length=100)
    members: list[Username] = Field(max_length=2000)
    services: list[ServiceId] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def check_team(self) -> Self:
        if not self.name.strip() or len(set(self.members)) != len(self.members):
            raise ValueError("Each team requires a name and unique members")
        return self


class Directory(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    teams: list[Team] = Field(default_factory=list, max_length=500)
    issuer: str = ""
    # Local username -> immutable subject from the configured issuer.
    subjects: dict[Username, Annotated[str, Field(min_length=1, max_length=255)]] = Field(
        default_factory=dict, max_length=5000
    )

    @model_validator(mode="after")
    def check_unique(self) -> Self:
        ids = [team.id for team in self.teams]
        services = [service for team in self.teams for service in team.services]
        for values in (ids, services, list(self.subjects.values())):
            if len(set(values)) != len(values):
                raise ValueError("Team IDs, service ownership and OIDC subjects must be unique")
        if self.subjects and (
            not self.issuer or not all(s.strip() for s in self.subjects.values())
        ):
            raise ValueError("Subject mappings require a pinned issuer and non-empty subjects")
        return self


def _unique_keys(items):
    mapping = dict(items)
    if len(mapping) != len(items):
        raise ValueError("Duplicate organization configuration key")
    return mapping


@lru_cache(maxsize=4)
def _read(path: Path) -> Directory:
    # Immutable per process. Apply changes by restarting all API instances together.
    try:
        if path.stat().st_size > 2_000_000:
            raise ValueError("Organization file too large")
        payload = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
        return Directory.model_validate(payload)
    except (ValueError, OSError):
        raise RuntimeError("Cannot load organization directory. Check ORGANIZATION_PATH.") from None


def directory() -> Directory:
    if not (config.team_isolation_enabled or config.oidc_enabled):
        return Directory()
    return _read(config.resolve_config_path(config.organization_path))


def validate_organization() -> None:
    if not (config.team_isolation_enabled or config.oidc_enabled):
        return
    if not (config.auth_enabled and config.web_login_enabled):
        raise RuntimeError("Organization features require API and browser authentication")
    data = directory()
    if config.team_isolation_enabled and not data.teams:
        raise RuntimeError("Team isolation requires a non-empty organization directory")
    if not config.oidc_enabled:
        return
    if not config.session_cookie_secure:
        raise RuntimeError("OIDC requires SESSION_COOKIE_SECURE=true")
    if (
        not data.subjects
        or data.issuer != config.oidc_issuer
        or config.admin_username.strip().casefold() in data.subjects
    ):
        raise RuntimeError("OIDC requires non-admin subject mappings for this issuer")
    if (
        not config.oidc_client_id.strip()
        or not config.oidc_client_secret.strip()
        or len(config.oidc_flow_secret.strip()) < 32
        or config.oidc_flow_secret in {config.oidc_client_secret, config.api_key}
    ):
        raise RuntimeError(
            "OIDC requires client credentials and an independent >=32 character flow key"
        )
    for url in (
        config.oidc_issuer,
        config.oidc_authorize_url,
        config.oidc_token_url,
        config.oidc_jwks_url,
        config.oidc_redirect_uri,
    ):
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or "\\" in url
            or any(c.isspace() for c in url)
        ):
            raise RuntimeError(
                "OIDC requires fixed HTTPS URLs without credentials, query or fragment"
            )
    if urlsplit(config.oidc_redirect_uri).path != "/api/auth/sso/callback":
        raise RuntimeError("Use /api/auth/sso/callback for the OIDC callback")


def allowed_services(request: Request) -> frozenset[str] | None:
    """None means deployment scope. An unassigned user has no visible services."""
    if not config.team_isolation_enabled:
        return None
    principal = getattr(request.state, "principal", None)
    if getattr(request.state, "auth_kind", None) == "api_key" or (
        principal is not None and principal.role == "admin"
    ):
        return None
    username = getattr(principal, "username", "")
    return frozenset(
        service
        for team in directory().teams
        if username in team.members
        for service in team.services
    )


def organization_summary(request: Request) -> dict:
    principal = getattr(request.state, "principal", None)
    admin = getattr(principal, "role", None) == "admin"
    scope = allowed_services(request)
    data = directory()
    teams = []
    for team in data.teams if config.team_isolation_enabled else []:
        if scope is not None and getattr(principal, "username", "") not in team.members:
            continue
        teams.append(
            {
                "id": team.id,
                "name": team.name,
                "services": team.services,
                "member_count": len(team.members),
                **({"members": team.members} if admin else {}),
            }
        )
    return {
        "enabled": config.team_isolation_enabled,
        "restricted": scope is not None,
        "sso_enabled": config.oidc_enabled,
        "sso_account": config.oidc_enabled and getattr(principal, "username", "") in data.subjects,
        "teams": teams,
    }
