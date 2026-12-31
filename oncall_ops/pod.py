"""Cluster-only lifecycle helpers. No .env, database or Kubernetes client required."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import signal
import sys
import time
from pathlib import Path


class PublisherHealth:
    """Finish the current Outbox batch on SIGTERM, then let the database close."""

    def __init__(self):
        self.stopping = False
        self.loop = None
        directory = os.environ.get("ONCALL_POD_STATE")
        self.directory = Path(directory) if directory else None
        if self.directory:
            for name in ("live", "ready"):
                (self.directory / name).unlink(missing_ok=True)
            self.loop = asyncio.get_running_loop()
            self.loop.add_signal_handler(signal.SIGTERM, self.stop)

    def stop(self):
        self.stopping = True

    def tick(self, *, ready=True):
        if self.directory:
            (self.directory / "live").touch()
            if ready and not self.stopping:
                (self.directory / "ready").touch()
            else:
                (self.directory / "ready").unlink(missing_ok=True)

    def close(self):
        if self.loop:
            self.loop.remove_signal_handler(signal.SIGTERM)


def fresh(path: Path, max_age: float) -> bool:
    try:
        return 0 <= time.time() - path.stat().st_mtime <= max_age
    except OSError:
        return False


def http_ready(*, monitor=False) -> bool:
    # Connect only to this Pod. Never forward the service key to proxies or redirects.
    connection = http.client.HTTPConnection("127.0.0.1", 8004 if monitor else 9900, timeout=5)
    try:
        if monitor:
            connection.request("GET", "/ops/live")
        else:
            connection.request("GET", "/ready", headers={"X-API-Key": os.environ["API_KEY"]})
        response = connection.getresponse()
        if response.status != 200:
            return False
        body = json.loads(response.read(65536))
        if monitor:
            return body.get("service") == "monitor"
        return body.get("data", {}).get("status") == "ready"
    except (OSError, ValueError, http.client.HTTPException, KeyError, AttributeError):
        return False
    finally:
        connection.close()


def check(action: str) -> bool:
    if action == "monitor":
        return http_ready(monitor=True)
    if action == "api":
        return http_ready()
    if action == "drain":
        Path(os.environ["ONCALL_DRAIN_FILE"]).touch()
        time.sleep(12)
        return True
    directory = Path(os.environ["ONCALL_POD_STATE"])
    if action == "worker":
        return (directory / "started").is_file() and fresh(directory / "heartbeat", 20)
    if action == "worker-live":
        # Exceed the longest supported task. A broker failover should affect
        # readiness first, not interrupt an active child process.
        return fresh(directory / "heartbeat", 1920)
    if action == "publisher":
        return fresh(directory / "ready", 30)
    if action == "publisher-live":
        return fresh(directory / "live", 240)
    raise ValueError("Unknown pod probe")


async def bootstrap():
    """Single Job before replicas race to initialize checkpoints and the first user."""
    from app.config import config
    from app.core.auth import validate_security_configuration
    from app.core.checkpoint import checkpoint_manager
    from app.core.milvus_client import milvus_manager
    from app.db.session import database_manager
    from app.services.auth_service import auth_service
    from app.services.catalog_schema import load_catalog

    validate_security_configuration()
    load_catalog(config.resolve_config_path(config.service_catalog_path))
    try:
        if not await database_manager.health_check():
            raise RuntimeError("PostgreSQL writer unavailable")
        await checkpoint_manager.initialize()
        await auth_service.ensure_bootstrap_user()
        await asyncio.to_thread(milvus_manager.connect)
    finally:
        milvus_manager.close()
        await checkpoint_manager.close()
        await database_manager.close()


if __name__ == "__main__":
    task = sys.argv[1]
    if task == "bootstrap":
        asyncio.run(bootstrap())
    elif task == "serve":
        # emptyDir survives container restarts in the same Pod.
        Path(os.environ["ONCALL_DRAIN_FILE"]).unlink(missing_ok=True)
        os.execv(
            sys.executable,
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "0.0.0.0",
                "--port",
                "9900",
                "--timeout-graceful-shutdown",
                "150",
            ],
        )
    else:
        raise SystemExit(0 if check(task) else 1)
