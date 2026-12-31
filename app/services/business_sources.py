"""Business source registry and offline preflight. No runtime credentials at import."""

import argparse
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.core.credentials import secrets_equal
from app.models.alerts import AlertmanagerWebhook
from app.services.catalog_schema import Identifier, load_catalog

SOURCE_PATTERN = r"(?:production|staging)-[a-z0-9][a-z0-9-]{0,51}"
SourceId = Annotated[str, StringConstraints(pattern=f"^{SOURCE_PATTERN}$", max_length=64)]
MAX_BYTES = 1_048_576


class Source(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    environment: Literal["production", "staging"]
    mode: Literal["shadow", "live", "drain", "disabled"] = "shadow"
    services: list[Identifier] = Field(min_length=1, max_length=100)
    token_files: list[str] = Field(default_factory=list, max_length=2, repr=False)


class Directory(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    sources: dict[SourceId, Source] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def bindings(self) -> Self:
        for name, spec in self.sources.items():
            if not name.startswith(f"{spec.environment}-"):
                raise ValueError("source must be namespaced by its environment")
            if len(set(spec.services)) != len(spec.services) or "manual" in spec.services:
                raise ValueError("invalid service allowlist")
        return self


def _unique(pairs):
    mapping = dict(pairs)
    if len(mapping) != len(pairs):
        raise ValueError("duplicate field")
    return mapping


def _invalid_number(_):
    raise ValueError("invalid number")


def decode(data: bytes) -> dict:
    if len(data) > MAX_BYTES:
        raise ValueError("size limit")
    raw = json.loads(
        data.decode("utf-8-sig"), object_pairs_hook=_unique, parse_constant=_invalid_number
    )
    if not isinstance(raw, dict):
        raise ValueError("expected object")
    return raw


def _read_token(token_file: str) -> str:
    path = Path(token_file)
    if not path.is_absolute() or not path.is_file():
        raise ValueError("missing secret file")
    with path.open("rb") as file:
        raw = file.read(4099)
    token = raw.removesuffix(b"\n").removesuffix(b"\r").decode("ascii")
    if not re.fullmatch(r"[A-Za-z0-9._~+/=-]{32,4096}", token) or token.lower().startswith(
        "replace-"
    ):
        raise ValueError("invalid token")
    return token


def catalog_binding(service: str, entry: dict) -> str:
    """Bind collection scope without copying log topics or metric expressions into jobs."""
    scope = [
        service,
        entry.get("prometheus_job", service),
        entry.get("metrics", {}),
        entry.get("cls", {}),
    ]
    return hashlib.sha256(json.dumps(scope, sort_keys=True, allow_nan=False).encode()).hexdigest()


@dataclass(frozen=True)
class Binding:
    name: str
    environment: str
    revision: str
    mappings: dict[str, str] = field(repr=False)


@dataclass
class Route:
    binding: Binding
    spec: Source
    catalog: dict = field(repr=False)
    tokens: list[str] = field(default_factory=list, repr=False)
    issues: list[str] = field(default_factory=list)
    services: list[dict] = field(default_factory=list)

    def authorize(self, headers: list[str]) -> bool:
        if self.issues or self.spec.mode == "disabled" or len(headers) != 1:
            return False
        accepted = False
        for key in self.tokens:
            accepted |= secrets_equal(headers[0], f"Bearer {key}")
        return accepted

    def public(self):
        return {
            "id": self.binding.name,
            "environment": self.spec.environment,
            "mode": self.spec.mode,
            "revision": self.binding.revision,
            "webhook": f"/api/alerts/sources/{self.binding.name}",
            "credentials": len(self.tokens),
            "ready": not self.issues and self.spec.mode != "disabled",
            "issues": self.issues,
            "services": self.services,
        }


def _service_card(name, entry):
    checks = {k: bool(entry.get(k)) for k in ("owner", "metrics", "runbook", "slo")}
    cls = entry.get("cls", {})
    checks["logs"] = bool(
        cls.get("region") and cls.get("topic_id") and not cls["topic_id"].startswith("replace-")
    )
    checks["alerts"] = bool(entry.get("alert_rules"))
    labels = {
        "owner": "负责人",
        "alerts": "告警规则",
        "metrics": "指标映射",
        "logs": "真实日志主题",
        "runbook": "处置手册",
        "slo": "服务目标",
    }
    return {
        "name": name,
        "owner": entry.get("owner", ""),
        "rules": entry.get("alert_rules", []),
        "depends_on": entry.get("depends_on", []),
        "checks": checks,
        "warnings": [f"请补充{label}" for k, label in labels.items() if not checks[k]],
    }


def load_sources(path: Path, catalog: dict, reserved=(), *, check_tokens=True) -> dict[str, Route]:
    with path.open("rb") as data:
        registry = Directory.model_validate(decode(data.read(MAX_BYTES + 1)))
    entries = {}
    claims: dict[str, list[str]] = {}
    for name, spec in registry.sources.items():
        services = {service: catalog.get(service, {}) for service in spec.services}
        revision = hashlib.sha256(
            json.dumps(
                [name, spec.environment, spec.mode, services], sort_keys=True, allow_nan=False
            ).encode()
        ).hexdigest()
        mappings = {key: catalog_binding(key, entry) for key, entry in services.items()}
        route = Route(Binding(name, spec.environment, revision, mappings), spec, catalog)
        entries[name] = route
        for service, entry in services.items():
            route.services.append(_service_card(service, entry))
            if not entry:
                route.issues.append(f"{service} 未在服务目录登记")
            elif not entry.get("alert_rules"):
                route.issues.append(f"{service} 缺少允许接入的告警规则")
            elif spec.mode == "live" and not all(
                entry.get(k) for k in ("owner", "metrics", "runbook")
            ):
                route.issues.append(f"{service} 正式接入需配置负责人、指标和处置手册")
        if spec.mode == "disabled":
            continue
        if not spec.token_files:
            route.issues.append("未配置凭据文件")
        for file in spec.token_files:
            if not check_tokens:
                continue
            try:
                token = _read_token(file)
            except (ValueError, OSError, RuntimeError):
                route.issues.append("凭据文件不可读或格式不正确，请核对挂载和长度")
                continue
            if token in reserved:
                route.issues.append("禁止复用平台或旧入口凭据")
            claims.setdefault(token, []).append(name)
            route.tokens.append(token)
    for owners in claims.values():
        if len(owners) > 1:
            for name in set(owners):
                entries[name].issues.append("凭据存在重复，请使用每个来源独享的独立凭据")
    return entries


def parse_webhook(raw: dict) -> AlertmanagerWebhook:
    # Reject ambiguous aliases and truncated batches before any side effect.
    if raw.get("truncatedAlerts", 0) != 0 or not raw.get("alerts"):
        raise ValueError("incomplete batch")
    for alert in raw["alerts"]:
        if not isinstance(alert, dict) or any(
            k in alert for k in ("starts_at", "ends_at", "generator_url")
        ):
            raise ValueError("invalid alert")
    payload = AlertmanagerWebhook.model_validate(raw)
    for alert in payload.alerts:
        fields = [
            *alert.labels,
            *alert.labels.values(),
            *alert.annotations,
            *alert.annotations.values(),
            alert.fingerprint,
        ]
        if any("\x00" in text or re.search(r"[\ud800-\udfff]", text) for text in fields):
            raise ValueError("invalid metadata")
    return payload


def match(route: Route, payload: AlertmanagerWebhook) -> dict:
    aliases = {
        alias.casefold(): service
        for service, entry in route.catalog.items()
        for alias in (service, entry.get("prometheus_job", service), *entry.get("aliases", []))
    }
    items = []
    for index, alert in enumerate(payload.alerts, 1):
        labels = alert.labels
        issues = []
        # Require an unambiguous registered identity; instance labels alone cannot grant access.
        candidates = [
            aliases.get(labels[key].casefold())
            for key in ("service", "job", "app")
            if key in labels
        ]
        service = candidates[0] if candidates and len(set(candidates)) == 1 else None
        if not service or service not in route.spec.services:
            service = None
            issues.append("服务未授权、未登记或 service、job、app 标签不一致")
        rule = labels.get("alertname")
        if rule not in route.catalog.get(service, {}).get("alert_rules", []):
            rule = None
            issues.append("告警规则不在该服务允许列表")
        if any(
            labels[key] != route.spec.environment for key in ("environment", "env") if key in labels
        ):
            issues.append("环境标签与来源不一致")
        if labels.get("oncall_route") not in (None, "diagnosis"):
            issues.append("此路由不允许触发诊断")
        if route.spec.mode == "drain" and alert.status != "resolved":
            issues.append("排空期间仅接收恢复通知")
        if route.spec.mode == "disabled":
            issues.append("来源已停用")
        if any(key.startswith("ingest_") for key in labels):
            issues.append("来源字段由服务端生成")
        items.append(
            {
                "index": index,
                "service": service,
                "rule": rule,
                "status": alert.status,
                "issues": issues,
            }
        )
    return {
        "valid": bool(items) and not any(i["issues"] for i in items),
        "mode": route.spec.mode,
        "received_alerts": len(items),
        "items": items,
    }


def main():
    parser = argparse.ArgumentParser(description="本地业务来源预检，不发起网络请求")
    parser.add_argument("path", type=Path)
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument(
        "--structure-only", action="store_true", help="仅验证结构与服务映射，跳过凭据文件加载"
    )
    args = parser.parse_args()
    try:
        routes = load_sources(
            args.path, load_catalog(args.catalog), check_tokens=not args.structure_only
        )
    except (ValueError, OSError, RecursionError, TypeError):
        print("来源或服务目录无效，请检查文件可读性、来源前缀、字段、重复项和大小")
        return 1
    if args.structure_only:
        print("仅检查结构，未验证凭据文件")
    for key, route in routes.items():
        print(key, route.spec.mode, "、".join(route.issues) or "检查通过")
        for card in route.services:
            if card["warnings"]:
                print(" ", card["name"], "、".join(card["warnings"]))
    return int(any(route.issues for route in routes.values()))


if __name__ == "__main__":
    raise SystemExit(main())
