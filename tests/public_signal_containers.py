"""Temporary loopback-only test services with no borrowed volumes or networks."""

import os
import re
import secrets
from contextlib import contextmanager

from oncall_ops.docker import DockerRunner


def replay_environment(catalog, db, broker, password, mq_password):
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "COMSPEC", "LANG"}
    return {
        **{k: v for k, v in os.environ.items() if k.upper() in allowed},
        "DATABASE_URL": f"postgresql+asyncpg://replay:{password}@{db}/signals",
        "CELERY_BROKER_URL": f"amqp://replay:{mq_password}@{broker}//",
        "ALERTMANAGER_WEBHOOK_TOKEN": secrets.token_hex(32),
        "DASHSCOPE_API_BASE": "http://127.0.0.1:1/v1",
        "DASHSCOPE_API_KEY": "offline-disposable-replay",
        "SERVICE_CATALOG_PATH": str(catalog),
        "USAGE_DATA_ORIGIN": "evaluation",
        "CLS_LOG_SPOOL_ENABLED": "false",
        "CLS_UPLOAD_ENABLED": "false",
        "LANGSMITH_TRACING": "false",
        "LANGCHAIN_TRACING_V2": "false",
        "DATABASE_AUTO_CREATE": "false",
    }


@contextmanager
def local_container(engine, owner, role, image, port, env, *, options=(), args=()):
    name = f"oncall-replay-{owner}-{role}"
    label = "oncall.replay.owner"
    command = [
        "run",
        "--pull",
        "never",
        "--rm",
        "--detach",
        "--name",
        name,
        "--label",
        f"{label}={owner}",
        "--publish",
        f"127.0.0.1::{port}",
    ]
    for key in env:
        command += ["--env", key]
    # Only secret names travel on the command line. No host directories, data
    # volumes or application networks are attached to either fresh instance.
    identity = engine.run([*command, *options, image, *args], env=env).strip()
    assert re.fullmatch("[0-9a-f]{64}", identity)
    try:
        address = engine.run(["port", identity, f"{port}/tcp"]).strip()
        assert re.fullmatch(r"127\.0\.0\.1:\d+", address)
        yield identity, address
    finally:
        # Use the immutable ID and check ownership immediately before stopping.
        ids = engine.run(["ps", "-aq", "--no-trunc", "--filter", f"id={identity}"]).splitlines()
        if ids:
            actual = engine.run(
                ["inspect", "--format", '{{index .Config.Labels "oncall.replay.owner"}}', identity]
            ).strip()
            assert ids == [identity] and actual == owner
            engine.run(["stop", "--time", "25", identity], timeout=45)


def local_docker():
    docker = DockerRunner()
    host = (
        os.environ.get("DOCKER_HOST")
        or docker.run(
            ["context", "inspect", "--format", '{{(index .Endpoints "docker").Host}}']
        ).strip()
    )
    assert host.startswith(("unix:///", "npipe:////./pipe/")), "Requires local Docker"
    return docker
