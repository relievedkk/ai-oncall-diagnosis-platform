"""Validate authorized preproduction targets and correlate replies with actual Ready pods."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import httpx

from app.core.fleet_identity import NONCE, RECEIPT, UID, receipt
from app.evaluation.field import strict_loads
from oncall_ops import cluster

GATEWAY = "X-Oncall-Capacity-Read"
READ_ROUTES = ("workspace", "jobs")
HOST = rf"(?:staging|preprod)\.(?:{cluster.LABEL}\.)+[a-z]{{2,63}}"
DIAGNOSIS = r"diag-[0-9a-f]{16}"


class Halt(RuntimeError):
    """Only fixed non-sensitive reason codes can be passed to the report."""


def read_object(path: Path, limit=8 * 1024 * 1024):
    with path.open("rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("文件超出验证上限")
    return strict_loads(data)


@dataclass(frozen=True)
class Target:
    slot: str
    zone: str
    host: str = field(repr=False)
    uid: str = field(repr=False)
    node: str = field(repr=False)


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime

    def check(self, seconds=0):
        now = datetime.now(UTC)
        if now < self.start or now + timedelta(seconds=seconds) >= self.end:
            raise Halt("outside_window")


@dataclass(frozen=True)
class Profile:
    targets: list[Target]
    release: str
    window: Window
    anchor: str = field(repr=False)
    marker: str = field(repr=False)
    token: str = field(repr=False)

    def environment(self):
        # A baseline must cover the very same deployment, serving pods and control job.
        values = [self.release, self.anchor, [[t.host, t.uid, t.node] for t in self.targets]]
        return {
            "release": self.release,
            "target_count": len(self.targets),
            "profile_digest": sha256(json.dumps(values).encode()).hexdigest(),
        }


def _instant(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value):
        raise ValueError("使用 UTC 时间")
    return datetime.fromisoformat(value)


def placements(raw, cfg, nodes, pods):
    if (
        not cfg.capacityReadProof
        or not cfg.publicHost.startswith(("staging.", "preprod."))
        or ".invalid" in cfg.model_dump_json()
        or cfg.image.endswith("0" * 64)
        or pods["kind"] not in {"PodList", "List"}
        or raw.keys() != {"schema", "release", "start", "end", "targets", "anchor"}
        or raw["schema"] != "oncall.fleet.targets.v1"
        or raw["release"] != cfg.release
        or type(raw["targets"]) is not list
        or not 2 <= len(raw["targets"]) <= 8
        or not re.fullmatch(DIAGNOSIS, raw["anchor"])
    ):
        raise ValueError("预生产目标声明或版本不正确")
    cluster.preflight(cfg, nodes)
    cluster.audit(cfg, nodes, pods)
    ready_nodes = {n["metadata"]["name"]: n for n in nodes["items"] if cluster.ready(n)}
    if len(ready_nodes) != sum(cluster.ready(n) for n in nodes["items"]):
        raise ValueError("节点名称重复")
    api = {}
    for item in pods["items"]:
        meta = item["metadata"]
        labels = meta.get("labels", {})
        if (
            not meta.get("deletionTimestamp")
            and meta["namespace"] == cfg.namespace
            and cluster.APP.items() <= labels.items()
            and labels.get(cluster.COMPONENT) == "api"
        ):
            container = next(c for c in item["spec"]["containers"] if c["name"] == "api")
            identity = [
                v
                for v in container.get("env", [])
                if v["name"] in ("ONCALL_PROBE_RELEASE", "ONCALL_PROBE_POD_UID")
            ]
            by_name = {v["name"]: v for v in identity}
            if (
                len(identity) != 2
                or len(by_name) != 2
                or by_name["ONCALL_PROBE_RELEASE"].get("value") != cfg.release
                or by_name["ONCALL_PROBE_POD_UID"]
                .get("valueFrom", {})
                .get("fieldRef", {})
                .get("fieldPath")
                != "metadata.uid"
                or meta["name"] in api
            ):
                raise ValueError("实例未设置预期的只读核验标识")
            api[meta["name"]] = item
    if len(raw["targets"]) != len(api) or len(api) != cfg.replicas["api"]:
        raise ValueError("须覆盖全部 API 副本")
    targets = []
    zones = {}
    for i, item in enumerate(raw["targets"]):
        if (
            set(item) != {"host", "pod"}
            or len(item["host"]) > 253
            or not re.fullmatch(HOST, item["host"])
            or item["host"].endswith((".example", ".invalid", ".localhost"))
        ):
            raise ValueError("需要逐实例的预生产域名")
        pod = api[item["pod"]]
        uid = pod["metadata"]["uid"]
        node = ready_nodes[pod["spec"]["nodeName"]]
        labels = node["metadata"]["labels"]
        zone = labels[cluster.ZONE]
        if (
            not re.fullmatch(UID, uid)
            or not zone
            or node["metadata"].get("deletionTimestamp")
            or node.get("spec", {}).get("unschedulable")
            or any(
                t["effect"] in ("NoSchedule", "NoExecute")
                for t in node.get("spec", {}).get("taints", [])
            )
        ):
            raise ValueError("API 身份或节点不可用")
        masked = zones.setdefault(zone, f"zone-{len(zones) + 1:02}")
        targets.append(Target(f"api-{i + 1:02}", masked, item["host"], uid, labels[cluster.HOST]))
    if len(zones) < 2 or any(
        len({getattr(t, key) for t in targets}) != len(targets) for key in ("host", "uid", "node")
    ):
        raise ValueError("目标域名、实例、主机不得重复，至少覆盖两个故障域")
    window = Window(_instant(raw["start"]), _instant(raw["end"]))
    if not timedelta(seconds=1) < window.end - window.start <= timedelta(hours=2):
        raise ValueError("测试窗口不可超过两小时")
    return targets, window


def from_files(args):
    raw = read_object(args.targets, 32768)
    cfg = cluster.Cluster.model_validate(read_object(args.cluster, 131072))
    nodes = read_object(args.nodes)
    pods = read_object(args.pods, 24 * 1024 * 1024)
    targets, window = placements(raw, cfg, nodes, pods)
    if args.confirm_release != cfg.release:
        raise ValueError("确认的部署版本不一致")
    allowed = os.getenv("ONCALL_FLEET_ORIGINS", "").split(",")
    marker = os.getenv("ONCALL_FLEET_MARKER", "")
    token = os.getenv("ONCALL_FLEET_TOKEN", "")
    if (
        sorted(allowed) != sorted("https://" + t.host for t in targets)
        or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", marker)
        or not re.fullmatch(r"[A-Za-z0-9._~-]{32,512}", token)
        or token == marker
        or any(
            v == os.getenv(k)
            for v in (token, marker)
            for k in (
                "API_KEY",
                "ALERTMANAGER_WEBHOOK_TOKEN",
                "DASHSCOPE_API_KEY",
                "MCP_CLS_TOKEN",
                "ADMIN_PASSWORD",
            )
        )
    ):
        raise ValueError("网关确认或只读授权无效")
    return Profile(targets, cfg.release, window, raw["anchor"], marker, token)


def validate_headers(response, uid, release, nonce, marker):
    if response.status_code != 200:
        raise Halt(f"http_{response.status_code}")
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise Halt("unexpected_encoding")
    if marker is not None and not secrets.compare_digest(
        response.headers.get(GATEWAY, "").encode(), marker.encode()
    ):
        raise Halt("gateway_mismatch")
    expected = receipt(uid, release, nonce, response.request.url.path)
    if not secrets.compare_digest(response.headers.get(RECEIPT, "").encode(), expected.encode()):
        raise Halt("identity_mismatch")


async def read(client, target, profile, route, timeout):
    profile.window.check(timeout)
    paths = {
        "live": "/live",
        "jobs": "/api/aiops/jobs?limit=1",
        "workspace": f"/api/aiops/workspace?limit=1&q={profile.anchor}",
    }
    nonce = uuid4().hex
    req = client.build_request(
        "GET",
        paths[route],
        headers={NONCE: nonce, "Accept-Encoding": "identity", "Cache-Control": "no-store"},
    )
    if req.url.scheme != "https" or req.url.host != target.host or req.url.port not in (None, 443):
        raise Halt("target_mismatch")
    req.headers.pop("cookie", None)
    req.headers.pop("authorization", None)
    if route != "live":
        req.headers["Authorization"] = "Bearer " + profile.token
    async with asyncio.timeout(timeout):
        response = await client.send(req, stream=True, follow_redirects=False)
        try:
            validate_headers(response, target.uid, profile.release, nonce, profile.marker)
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > 131072:
                    raise Halt("read_size")
                body.extend(chunk)
            data = strict_loads(bytes(body))
            if route == "live":
                if data.get("status") != "alive":
                    raise Halt("not_alive")
                return None
            rows = data.get("jobs")
            if type(rows) is not list or len(rows) != 1 or not isinstance(rows[0], dict):
                raise Halt("invalid_response")
            row = rows[0]
            if (
                not isinstance(row.get("diagnosis_id"), str)
                or not row["diagnosis_id"]
                or not (isinstance(row.get("status"), str) and row["status"])
            ):
                raise Halt("invalid_response")
            if route == "workspace":
                if (
                    type(data.get("total")) is not int
                    or data["total"] != 1
                    or row["diagnosis_id"] != profile.anchor
                    or row["status"] != "completed"
                    or row.get("alert_status") != "resolved"
                    or not isinstance(row.get("service"), str)
                    or not row["service"]
                    or row.get("trigger") != "alertmanager"
                    or not isinstance(row.get("alert_name"), str)
                    or not row["alert_name"]
                    or type(row.get("attempt_count")) is not int
                    or row["attempt_count"] < 1
                ):
                    raise Halt("anchor_mismatch")
                return (
                    row["diagnosis_id"],
                    row["service"],
                    row.get("alert_name"),
                    row["status"],
                    row["alert_status"],
                    row["attempt_count"],
                    row.get("completed_at"),
                    row.get("resolved_at"),
                    row.get("ingest_revision"),
                )
            return None
        finally:
            await response.aclose()


async def handshake(clients, active, profile, timeout, expected=None):
    # Check every identity without credentials before the first authenticated request.
    for t in active:
        await read(clients[t.slot], t, profile, "live", timeout)
    for t in active:
        result = await read(clients[t.slot], t, profile, "workspace", timeout)
        if expected is not None and result != expected:
            raise Halt("anchor_mismatch")
        expected = result
    return expected


def client_for(target, timeout):
    return httpx.AsyncClient(
        base_url="https://" + target.host, timeout=timeout, follow_redirects=False, trust_env=False
    )
