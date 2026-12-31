"""Build an isolated Alertmanager configuration from an approved registry, without secrets."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from app.services.business_sources import MAX_BYTES, decode, load_sources, match, parse_webhook
from app.services.catalog_schema import load_catalog


def endpoint(origin: str, *, local: bool, environment: str) -> str:
    if local:
        if environment != "staging" or not re.fullmatch(
            r"http://127\.0\.0\.1:[1-9][0-9]{3,4}", origin
        ):
            raise ValueError("local staging only")
    elif not re.fullmatch(r"https://[a-z0-9.-]{1,253}(?::[1-9][0-9]{0,4})?", origin):
        raise ValueError("expected HTTPS origin")
    parsed = urlsplit(origin)
    if parsed.port is not None and not 0 < parsed.port < 65536:
        raise ValueError("invalid port")
    labels = (parsed.hostname or "").split(".")
    if not local and (
        len(labels) < 2
        or labels[-1].isdigit()
        or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
    ):
        raise ValueError("expected DNS name")
    return origin


def _credential_path(value, local):
    if (
        not isinstance(value, str)
        or len(value) > 512
        or not value.isprintable()
        or value != value.strip()
        or any(c in value for c in "{}$")
    ):
        raise ValueError("invalid sender file")
    path = Path(value) if local else PurePosixPath(value)
    if (
        not path.is_absolute()
        or ".." in path.parts
        or not path.name
        or (not local and ("\\" in value or value.startswith("//")))
    ):
        raise ValueError("use an absolute mounted file")
    return value


def sender(route, origin, credential_file, *, local=False):
    """Generate single-alert groups with exact label matchers, no fallback to a live endpoint."""
    if route.issues or route.spec.mode not in ("live", "shadow"):
        raise ValueError("route not available for onboarding")
    origin = endpoint(origin, local=local, environment=route.spec.environment)
    token_file = _credential_path(credential_file, local)
    receiver = "business-" + route.binding.name
    entries = []
    seen = set()
    for service in route.services:
        for rule in service["rules"]:
            pair = (service["name"], rule)
            if pair in seen or not rule.strip() or len(entries) >= 2048:
                raise ValueError("duplicate or excessive routing rules")
            seen.add(pair)
            labels = {
                "environment": route.spec.environment,
                "oncall_route": "diagnosis",
                "service": service["name"],
                "alertname": rule,
            }
            entries.append(
                {
                    "receiver": receiver,
                    "matchers": [
                        key + "=" + json.dumps(value, ensure_ascii=False)
                        for key, value in labels.items()
                    ],
                }
            )
    if not entries:
        raise ValueError("no rule")
    webhook = {
        "url": origin + "/api/alerts/sources/" + route.binding.name,
        "send_resolved": True,
        "http_config": {
            "follow_redirects": False,
            "authorization": {"type": "Bearer", "credentials_file": token_file},
        },
    }
    return {
        "route": {
            "receiver": "unmatched",
            "group_by": ["..."],
            "group_wait": "1s" if local else "10s",
            "group_interval": "2s" if local else "30s",
            "repeat_interval": "1h",
            "routes": entries,
        },
        "receivers": [{"name": "unmatched"}, {"name": receiver, "webhook_configs": [webhook]}],
    }


def inspect_sample(route, path: Path):
    """Validate the narrower generated sender contract as well as the API mapping."""
    with path.open("rb") as f:
        raw = decode(f.read(MAX_BYTES + 1))
    payload = parse_webhook(raw)
    result = match(route, payload)
    for item, alert in zip(result["items"], payload.alerts, strict=True):
        if (
            alert.labels.get("service") != item["service"]
            or alert.labels.get("environment") != route.spec.environment
            or alert.labels.get("oncall_route") != "diagnosis"
        ):
            item["issues"].append("需提供规范 service、environment 和 oncall_route=diagnosis")
    result["valid"] = result["valid"] and not any(r["issues"] for r in result["items"])
    return result


def main(argv=None):
    p = argparse.ArgumentParser(
        description="生成独立 Alertmanager 接收配置。只在本机检查，不发送请求。"
    )
    p.add_argument("--catalog", required=True, type=Path)
    p.add_argument("--sources", required=True, type=Path)
    p.add_argument("--source", required=True)
    p.add_argument("--origin", required=True)
    p.add_argument("--sender-token-file", required=True, help="发送端挂载路径，不提供令牌值")
    p.add_argument("--sample", type=Path, help="可选的脱敏告警批次")
    p.add_argument("--out", type=Path, required=True, help="新的独立配置文件，禁止覆盖")
    p.add_argument("--local-lab", action="store_true", help="仅预生产回环地址允许 HTTP")
    args = p.parse_args(argv)
    try:
        routes = load_sources(args.sources, load_catalog(args.catalog), check_tokens=False)
        route = routes[args.source]
        if not route.spec.token_files:
            raise ValueError("receiver file not declared")
        cfg = sender(route, args.origin, args.sender_token_file, local=args.local_lab)
        if args.sample:
            result = inspect_sample(route, args.sample)
            if not result["valid"]:
                print(json.dumps(result, ensure_ascii=False), file=sys.stderr)
                return 1
        with args.out.open("x", encoding="utf8") as output:
            json.dump(cfg, output, indent=2, ensure_ascii=False)
            output.write("\n")
        print(
            json.dumps(
                {
                    "source": route.binding.name,
                    "revision": route.binding.revision,
                    "mode": route.spec.mode,
                    "rules": len(cfg["route"]["routes"]),
                    "sample_checked": bool(args.sample),
                    "credentials_checked": False,
                    "deployed": False,
                },
                ensure_ascii=False,
            )
        )
        return 0
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
        print(
            "生成失败，请检查来源、规则、地址、凭据文件路径、样例和输出文件是否已存在。",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
