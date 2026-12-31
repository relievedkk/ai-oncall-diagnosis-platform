"""Release preflight for the AI OnCall platform.

The command is intentionally dependency-light so it can run before the Python
environment is installed.  It reports configuration, repository and live
dependency checks separately.  Use ``--strict`` in CI or a release job.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_FILES = (
    "pyproject.toml",
    "uv.lock",
    "alembic.ini",
    "migrations",
    "static/index.html",
    "README.md",
)


def _environment() -> dict[str, str]:
    values: dict[str, str] = {}
    env_file = ROOT / ".env"
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("\"'")
    values.update(os.environ)
    return values


def check_files() -> tuple[bool, str]:
    missing = [item for item in REQUIRED_FILES if not (ROOT / item).exists()]
    return (not missing, "all required release files present" if not missing else f"missing {missing}")


def check_security() -> tuple[bool, str]:
    env = _environment()
    auth_enabled = env.get("AUTH_ENABLED", "true").lower() in {"1", "true", "yes", "on"}
    host = env.get("HOST", "127.0.0.1").strip().lower()
    api_key = env.get("API_KEY", "")
    webhook = env.get("ALERTMANAGER_WEBHOOK_TOKEN", "")
    errors: list[str] = []
    if auth_enabled and len(api_key) < 32:
        errors.append("API_KEY must contain at least 32 characters")
    if len(webhook) < 32:
        errors.append("ALERTMANAGER_WEBHOOK_TOKEN must contain at least 32 characters")
    if env.get("WEB_LOGIN_ENABLED", "false").lower() in {"1", "true", "yes", "on"}:
        if host not in {"127.0.0.1", "localhost", "::1"} and env.get(
            "SESSION_COOKIE_SECURE", "false"
        ).lower() not in {"1", "true", "yes", "on"}:
            errors.append("SESSION_COOKIE_SECURE=true is required for web login off loopback")
    if env.get("MCP_CLS_MODE", "official").lower() == "mock" and env.get(
        "ALLOW_MOCK_CLS", "false"
    ).lower() not in {"1", "true", "yes", "on"}:
        errors.append("MCP_CLS_MODE=mock requires explicit ALLOW_MOCK_CLS=true")
    return (not errors, "security configuration passes" if not errors else "; ".join(errors))


def check_migrations() -> tuple[bool, str]:
    try:
        result = subprocess.run(
            [sys.executable, "-m", "alembic", "heads"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except OSError as exc:
        return False, f"unable to invoke alembic: {exc}"
    if result.returncode:
        return False, (result.stderr or result.stdout).strip()[-500:]
    head = next((line.strip() for line in result.stdout.splitlines() if line.strip()), "")
    return (bool(head), f"migration head {head}" if head else "no migration head found")


def check_live(url: str) -> tuple[bool, str]:
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            body = response.read(512).decode("utf-8", "replace")
            return response.status < 500, f"HTTP {response.status} {body[:120]}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, str(exc)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true", help="exit non-zero on any failed check")
    parser.add_argument("--live", action="store_true", help="probe the configured service live endpoint")
    parser.add_argument("--json", action="store_true", help="emit machine-readable output")
    args = parser.parse_args()

    checks: list[dict[str, object]] = []
    for name, function in (("files", check_files), ("security", check_security), ("migrations", check_migrations)):
        ok, detail = function()
        checks.append({"name": name, "ok": ok, "detail": detail})
    if args.live:
        env = _environment()
        host = env.get("HOST", "127.0.0.1")
        port = env.get("PORT", "9900")
        ok, detail = check_live(f"http://{host}:{port}/live")
        checks.append({"name": "live", "ok": ok, "detail": detail})

    failed = [item for item in checks if not item["ok"]]
    if args.json:
        print(json.dumps({"root": str(ROOT), "checks": checks, "passed": not failed}, ensure_ascii=False))
    else:
        for item in checks:
            print(f"[{ 'PASS' if item['ok'] else 'FAIL' }] {item['name']}: {item['detail']}")
    return 1 if args.strict and failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
