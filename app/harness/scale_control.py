"""One opt-in HTTPS capability: add one replica or undo that same operation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.config import config
from app.harness.contracts import ActionIntent, ExecutionResult, PreparedAction, ScaleOutIntent

LIVE_ADAPTER = "scale_https"
LIVE_REASON = "scale_https_approval"
SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def control_origin() -> str:
    value = config.remediation_control_origin
    if re.fullmatch(r"https://[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}(?::[1-9]\d{0,4})?", value):
        try:
            parts = urlsplit(value)
            if (
                parts.hostname
                and parts.port != 0
                and all(
                    label
                    and len(label) <= 63
                    and not label.startswith("-")
                    and not label.endswith("-")
                    for label in parts.hostname.split(".")
                )
            ):
                return value
        except ValueError:
            pass
    raise RuntimeError("REMEDIATION_CONTROL_ORIGIN requires a bare HTTPS origin")


def control_token() -> str:
    path = Path(config.remediation_control_token_file)
    try:
        if path.is_absolute() and path.is_file():
            with path.open("rb") as secret:
                raw = secret.read(4100)
            token = raw.rstrip(b"\r\n")
            if len(raw) < 4100 and re.fullmatch(rb"[A-Za-z0-9._~+/-]{32,4094}={0,2}", token):
                return token.decode("ascii")
    except (OSError, ValueError):
        pass
    raise ValueError("control credential unavailable")


def profile(service: str, policy: dict[str, Any]) -> str:
    modes = policy.get("allowed_modes")
    actions = policy.get("allowed_actions")
    maximum = policy.get("max_replicas")
    if (
        config.remediation_adapter != LIVE_ADAPTER
        or config.remediation_mode != "assisted"
        or not SERVICE.fullmatch(service)
        or policy.get("enabled") is not True
        or policy.get("scale_https") is not True
        or policy.get("stateless") is not True
        or not isinstance(modes, list)
        or "assisted" not in modes
        or not isinstance(actions, list)
        or "scale_out" not in actions
        or type(maximum) is not int
        or not 2 <= maximum <= 10000
    ):
        raise ValueError("target is not authorized for controlled scaling")
    encoded = json.dumps([LIVE_ADAPTER, control_origin(), service, policy], sort_keys=True)
    return hashlib.sha256(encoded.encode()).hexdigest()


class ScaleState(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    service: str
    revision: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,128}$")
    last_change: str | None = Field(max_length=64)
    desired_replicas: int = Field(ge=0, le=10000)
    available_replicas: int = Field(ge=0, le=10000)
    settled: bool
    guards_passed: bool


async def small_json(response: httpx.Response) -> dict:
    if (
        response.status_code != 200
        or response.headers.get("content-encoding", "identity") != "identity"
    ):
        raise ValueError("unexpected status or encoding")
    data = bytearray()
    async for chunk in response.aiter_bytes():
        if len(data) + len(chunk) > 16384:
            raise ValueError("oversize response")
        data.extend(chunk)
    result = json.loads(data)
    if not isinstance(result, dict):
        raise ValueError("unexpected response")
    return result


async def replica_evidence(service: str) -> dict[str, Any] | None:
    """Obtain an independent baseline using a fixed recording rule. No control credentials."""
    if not SERVICE.fullmatch(service):
        return None
    try:
        async with (
            asyncio.timeout(5),
            httpx.AsyncClient(
                trust_env=False, follow_redirects=False, headers={"Accept-Encoding": "identity"}
            ) as client,
            client.stream(
                "GET",
                config.prometheus_base_url.rstrip("/") + "/api/v1/query",
                params={"query": f'oncall_desired_replicas{{service="{service}"}}'},
            ) as response,
        ):
            body = await small_json(response)
        if body["status"] != "success" or body["data"]["resultType"] != "vector":
            return None
        (series,) = body["data"]["result"]
        if series["metric"]["service"] != service:
            return None
        timestamp, raw = series["value"]
        if not re.fullmatch(r"[1-9][0-9]{0,3}", raw) or type(timestamp) not in (float, int):
            return None
        collected = datetime.now(UTC).isoformat()
        observed = datetime.fromtimestamp(timestamp, UTC).isoformat()
        return {
            "evidence_type": "metric",
            "source": "prometheus.oncall_desired_replicas",
            "success": True,
            "collected_at": collected,
            "summary": f"{service} · 期望副本数 {raw} · {observed}",
            "payload": {
                "success": True,
                "service_name": service,
                "metric": "oncall_desired_replicas",
                "live_replica_count": int(raw),
                "data_points": [{"timestamp": observed, "value": int(raw)}],
            },
        }
    except (
        httpx.HTTPError,
        TimeoutError,
        ValueError,
        OSError,
        TypeError,
        KeyError,
        OverflowError,
        RecursionError,
    ):
        return None


class ScaleControlAdapter:
    """Persist a precondition before any write. A POST response never proves success."""

    def __init__(
        self,
        action_id: str,
        service: str,
        baseline: int,
        deadline: datetime,
        authorize: Callable[[bool], Awaitable[None]],
    ) -> None:
        if str(UUID(action_id)) != action_id or not SERVICE.fullmatch(service):
            raise ValueError("invalid target")
        self.action_id = action_id
        self.service = service
        self.baseline = baseline
        self.deadline = deadline
        self.authorize = authorize
        self.endpoint = f"{control_origin()}/v1/services/{service}"
        self._failed_revision: str | None = None

    async def _request(self, *, revision: str | None = None, rollback: bool = False) -> dict:
        try:
            headers = {
                "Authorization": f"Bearer {control_token()}",
                "Accept-Encoding": "identity",
                "Cache-Control": "no-store",
            }
            payload = None
            operation = "rollback" if rollback else "scale"
            if revision is not None:
                key = self.action_id + ("-rollback" if rollback else "")
                headers.update({"Idempotency-Key": key, "If-Match": f'"{revision}"'})
                payload = {
                    "action_id": self.action_id,
                    "expected_replicas": self.baseline + int(rollback),
                    "desired_replicas": self.baseline + int(not rollback),
                }
                if not rollback:
                    payload["expires_at"] = self.deadline.isoformat()
            async with (
                httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=5) as client,
                client.stream(
                    "GET" if revision is None else "POST",
                    f"{self.endpoint}/{operation}",
                    json=payload,
                    headers=headers,
                ) as response,
            ):
                if revision is not None and response.status_code in (403, 409, 412, 422):
                    return {"accepted": False, "action_id": self.action_id}
                return await small_json(response)
        except Exception:
            # Never expose raw HTTP failures, response content, URLs or credentials.
            raise TimeoutError("control outcome unavailable") from None

    async def _state(self) -> ScaleState:
        try:
            data = ScaleState.model_validate(await self._request())
            if data.service == self.service:
                return data
        except ValueError:
            pass
        raise ValueError("invalid control state")

    def _prepared(self, intent: ActionIntent, revision: str) -> PreparedAction:
        if (
            not isinstance(intent, ScaleOutIntent)
            or intent.service_name != self.service
            or not isinstance(revision, str)
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", revision)
        ):
            raise ValueError("inconsistent scale grant")
        return PreparedAction(
            intent=intent,
            pre_change_snapshot={"desired_replicas": self.baseline, "revision": revision},
            verification_spec={"kind": "scale_out", "target_replicas": self.baseline + 1},
            rollback_token=self.action_id,
        )

    def validate_prepared(self, prepared: PreparedAction) -> str:
        revision = prepared.pre_change_snapshot.get("revision")
        if self._prepared(prepared.intent, revision) != prepared:
            raise ValueError("inconsistent precondition")
        return revision

    async def prepare(self, intent: ActionIntent) -> PreparedAction:
        state = await self._state()
        if (
            not state.settled
            or not state.guards_passed
            or state.last_change == self.action_id
            or state.desired_replicas != self.baseline
            or state.available_replicas != self.baseline
        ):
            raise ValueError("scale precondition failed")
        return self._prepared(intent, state.revision)

    async def execute(self, prepared: PreparedAction) -> ExecutionResult:
        revision = self.validate_prepared(prepared)
        try:
            await self.authorize(False)
        except Exception:
            raise ValueError("scale authorization revoked") from None
        if datetime.now(UTC) >= self.deadline:
            raise ValueError("scale approval expired")
        response = await self._request(revision=revision)
        if response.get("accepted") is False and response.get("action_id") == self.action_id:
            return ExecutionResult(success=False, details={"rejected": True})
        if response.get("accepted") is not True or response.get("action_id") != self.action_id:
            raise TimeoutError("scale acknowledgement unavailable")
        return ExecutionResult(
            success=True, details={"accepted": True, "desired_replicas": self.baseline + 1}
        )

    async def _settled(self, rollback: bool = False) -> ScaleState:
        key = self.action_id + ("-rollback" if rollback else "")
        while True:
            state = await self._state()
            if state.last_change != key or state.desired_replicas != self.baseline + int(
                not rollback
            ):
                raise ValueError("cannot attribute state to this operation")
            if state.settled:
                return state
            await asyncio.sleep(1)

    async def observe(self, prepared: PreparedAction) -> dict[str, Any]:
        revision = self.validate_prepared(prepared)
        state = await self._settled()
        if state.revision == revision:
            return {"known": False}
        self._failed_revision = state.revision
        return {
            "known": True,
            "success": True,
            "desired_replicas": state.desired_replicas,
            "available_replicas": state.available_replicas,
            "guards_passed": state.guards_passed,
        }

    async def rollback(self, prepared: PreparedAction) -> ExecutionResult:
        self.validate_prepared(prepared)
        state = await self._settled()
        if state.revision != self._failed_revision or (
            state.guards_passed and state.available_replicas >= state.desired_replicas
        ):
            raise ValueError("rollback precondition changed")
        try:
            await self.authorize(True)
        except Exception:
            raise ValueError("rollback authorization revoked") from None
        try:
            response = await self._request(revision=state.revision, rollback=True)
            if response.get("accepted") is False:
                return ExecutionResult(success=False, details={"rollback_rejected": True})
        except TimeoutError:
            # The inverse write may have committed. Never replay it.
            pass
        restored = await self._settled(rollback=True)
        return ExecutionResult(
            success=restored.revision != state.revision
            and restored.guards_passed
            and restored.available_replicas == self.baseline,
            details={
                "rollback": True,
                "desired_replicas": restored.desired_replicas,
                "available_replicas": restored.available_replicas,
            },
        )
