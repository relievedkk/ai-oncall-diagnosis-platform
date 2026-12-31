"""Bounded online adapters for public incident feeds.

The monitor produces normalized observations only. It never turns a public
status feed into a production root-cause claim without scoped business
evidence and a human or policy decision.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

from app.config import config
from app.core.metrics import PUBLIC_DATA_ACTIVE_INCIDENTS, PUBLIC_DATA_SOURCES_UP


class PublicSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z][a-z0-9-]{2,63}$")
    kind: str = Field(pattern=r"^(google_status|statuspage)$")
    url: HttpUrl
    license: str = Field(min_length=3, max_length=240)
    enabled: bool = True
    interval_seconds: int = Field(default=900, ge=60, le=86400)

    @field_validator("url")
    @classmethod
    def public_https_only(cls, value: HttpUrl) -> HttpUrl:
        parsed = urlparse(str(value))
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValueError("public source must use HTTPS")
        return value


class SourceRegistry(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_name: str = Field(alias="schema", pattern=r"^oncall\.public\.source-registry\.v1$")
    sources: list[PublicSource] = Field(min_length=1, max_length=32)

    @property
    def schema(self) -> str:
        return self.schema_name


class PublicObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_name: str = Field(default="oncall.public.observation.v1", alias="schema")
    source_id: str
    source_kind: str
    incident_id: str
    observed_at: datetime
    started_at: datetime | None = None
    ended_at: datetime | None = None
    status: str = Field(pattern=r"^(active|resolved|unknown)$")
    severity: str = Field(default="unknown", max_length=32)
    title: str = Field(default="", max_length=500)
    entities: list[str] = Field(default_factory=list, max_length=64)
    signals: list[str] = Field(default_factory=list, max_length=32)
    source_url: HttpUrl
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class _SourceState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: PublicSource
    status: str = Field(default="never_checked", pattern=r"^(never_checked|ok|error|disabled)$")
    checked_at: datetime | None = None
    latency_ms: int | None = None
    http_status: int | None = None
    observation_count: int = 0
    active_count: int = 0
    error: str = ""
    content_sha256: str = ""
    etag: str = ""
    last_modified: str = ""
    observations: list[PublicObservation] = Field(default_factory=list, max_length=100)


_ALLOWED_HOSTS = {"status.cloud.google.com", "www.githubstatus.com"}


def _load_registry() -> SourceRegistry:
    path = config.resolve_config_path(config.public_sources_path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("public source registry is missing or linked")
    raw = json.loads(path.read_text(encoding="utf-8"))
    registry = SourceRegistry.model_validate(raw)
    seen: set[str] = set()
    for source in registry.sources:
        if source.id in seen:
            raise ValueError(f"duplicate public source: {source.id}")
        seen.add(source.id)
        host = urlparse(str(source.url)).hostname
        if host not in _ALLOWED_HOSTS:
            raise ValueError(f"public source host is not allowlisted: {host}")
    return registry


def _timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, UTC)
    if isinstance(value, str):
        text = value.strip().replace("Z", "+00:00")
        try:
            result = datetime.fromisoformat(text)
        except ValueError:
            return None
        return result if result.tzinfo else result.replace(tzinfo=UTC)
    return None


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _bounded_json(raw: bytes) -> Any:
    if len(raw) > config.public_data_max_bytes:
        raise ValueError("public response exceeds configured byte limit")
    return json.loads(raw)


def _normalize_google(source: PublicSource, payload: Any, digest: str, observed_at: datetime) -> list[PublicObservation]:
    if not isinstance(payload, list):
        raise ValueError("Google status response must be an array")
    rows: list[PublicObservation] = []
    for item in payload[:100]:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        products = item.get("affected_products") or []
        entities = [str(p.get("title") or p.get("id"))[:160] for p in products if isinstance(p, dict)]
        ended = _timestamp(item.get("end"))
        rows.append(PublicObservation(
            source_id=source.id,
            source_kind=source.kind,
            incident_id=hashlib.sha256(str(item["id"]).encode()).hexdigest()[:24],
            observed_at=observed_at,
            started_at=_timestamp(item.get("begin")),
            ended_at=ended,
            status="resolved" if ended else "active",
            severity=str(item.get("severity") or "unknown"),
            title=str(item.get("summary") or item.get("title") or "")[:500],
            entities=entities,
            signals=["public_status_incident"],
            source_url=source.url,
            source_sha256=digest,
        ))
    return rows


def _normalize_statuspage(source: PublicSource, payload: Any, digest: str, observed_at: datetime) -> list[PublicObservation]:
    items = payload.get("incidents") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ValueError("Statuspage response must contain incidents")
    rows: list[PublicObservation] = []
    for item in items[:100]:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        updated = _timestamp(item.get("updated_at"))
        resolved = str(item.get("status") or "").casefold() in {"resolved", "postmortem"}
        rows.append(PublicObservation(
            source_id=source.id,
            source_kind=source.kind,
            incident_id=hashlib.sha256(str(item["id"]).encode()).hexdigest()[:24],
            observed_at=observed_at,
            started_at=_timestamp(item.get("created_at")),
            ended_at=updated if resolved else None,
            status="resolved" if resolved else "active",
            severity=str(item.get("impact") or "unknown"),
            title=str(item.get("name") or "")[:500],
            entities=[],
            signals=["public_status_incident"],
            source_url=source.url,
            source_sha256=digest,
        ))
    return rows


async def _read_source(source: PublicSource, previous: _SourceState | None = None) -> tuple[int, bytes, int, dict[str, str]]:
    started = time.monotonic()
    async with httpx.AsyncClient(
        timeout=config.public_data_request_timeout_seconds,
        trust_env=False,
        follow_redirects=False,
        headers={
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": "OnCall-public-monitor/1",
            **({"If-None-Match": previous.etag} if previous and previous.etag else {}),
            **({"If-Modified-Since": previous.last_modified} if previous and previous.last_modified else {}),
        },
    ) as client:
        async with client.stream("GET", str(source.url)) as response:
            latency = round((time.monotonic() - started) * 1000)
            if response.status_code == 304:
                return response.status_code, b"", latency, dict(response.headers)
            response.raise_for_status()
            data = bytearray()
            async for block in response.aiter_bytes(32768):
                if len(data) + len(block) > config.public_data_max_bytes:
                    raise ValueError("public response exceeds configured byte limit")
                data.extend(block)
            return response.status_code, bytes(data), round((time.monotonic() - started) * 1000), dict(response.headers)


class PublicDataMonitor:
    def __init__(self) -> None:
        self._states: dict[str, _SourceState] = {}
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._check_lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if not config.public_data_monitor_enabled or self.running:
            return
        self._task = asyncio.create_task(self._loop(), name="public-data-monitor")
        logger.info("Public data monitor started")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    async def _loop(self) -> None:
        await self.check_now()
        while True:
            try:
                interval = min(
                    source.interval_seconds
                    for source in _load_registry().sources
                    if source.enabled
                )
            except (OSError, ValueError, TypeError):
                interval = config.public_data_monitor_interval_seconds
            await asyncio.sleep(max(60, interval))
            await self.check_now()

    async def check_now(self) -> dict[str, Any]:
        async with self._check_lock:
            registry = _load_registry()
            results = []
            for source in registry.sources:
                results.append(await self.check_source(source))
            snapshot = self.snapshot(registry=registry, results=results)
            PUBLIC_DATA_SOURCES_UP.set(snapshot["ok_sources"])
            PUBLIC_DATA_ACTIVE_INCIDENTS.set(snapshot["active_incidents"])
            return snapshot

    async def check_source(self, source: PublicSource) -> dict[str, Any]:
        if not source.enabled:
            state = _SourceState(source=source, status="disabled")
            self._states[source.id] = state
            return state.model_dump(mode="json", by_alias=True)
        try:
            previous = self._states.get(source.id)
            status, raw, latency, response_headers = await _read_source(source, previous)
            if status == 304 and previous is not None:
                state = previous.model_copy(update={
                    "status": "ok",
                    "checked_at": datetime.now(UTC),
                    "latency_ms": latency,
                    "http_status": 304,
                    "etag": response_headers.get("etag", previous.etag),
                    "last_modified": response_headers.get("last-modified", previous.last_modified),
                    "error": "",
                })
                async with self._lock:
                    self._states[source.id] = state
                return state.model_dump(mode="json", by_alias=True)
            payload = _bounded_json(raw)
            observed_at = datetime.now(UTC)
            digest = _sha(raw)
            if source.kind == "google_status":
                observations = _normalize_google(source, payload, digest, observed_at)
            else:
                observations = _normalize_statuspage(source, payload, digest, observed_at)
            state = _SourceState(
                source=source,
                status="ok",
                checked_at=observed_at,
                latency_ms=latency,
                http_status=status,
                observation_count=len(observations),
                active_count=sum(x.status == "active" for x in observations),
                content_sha256=digest,
                etag=response_headers.get("etag", ""),
                last_modified=response_headers.get("last-modified", ""),
                observations=observations,
            )
        except Exception as exc:
            logger.warning("Public source {} check failed: {}", source.id, str(exc)[:200])
            state = _SourceState(
                source=source,
                status="error",
                checked_at=datetime.now(UTC),
                error=f"{type(exc).__name__}: {str(exc)[:240]}",
            )
        async with self._lock:
            self._states[source.id] = state
        return state.model_dump(mode="json", by_alias=True)

    def snapshot(self, *, registry: SourceRegistry | None = None, results: list[dict] | None = None) -> dict[str, Any]:
        states = results or [value.model_dump(mode="json", by_alias=True) for value in self._states.values()]
        return {
            "schema": "oncall.public.monitor.v1",
            "scope": "public",
            "production_eligible": False,
            "running": self.running,
            "checked_sources": len(states),
            "ok_sources": sum(x.get("status") == "ok" for x in states),
            "active_incidents": sum(x.get("active_count", 0) for x in states),
            "sources": states,
            "generated_at": datetime.now(UTC).isoformat(),
        }


public_data_monitor = PublicDataMonitor()
