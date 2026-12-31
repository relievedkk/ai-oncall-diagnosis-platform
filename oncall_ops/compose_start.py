"""Prepare the same local Worker mounts for managed and quick Windows startup."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from oncall_ops.common import read_env
from oncall_ops.docker import DockerRunner
from oncall_ops.spool_mount import DEFAULT_IMAGE, SPOOL_PATH, spool_enabled, verified_spool_mount


def start_project_services(
    docker, root: Path, data: Path, environment: dict, *, pinned=False, remove_orphans=False
) -> None:
    """Check a shared log directory before launching services. Never change .env."""
    if not pinned:
        from oncall_ops.worker_catalog import check_workspace_catalog

        check_workspace_catalog(root, environment)
    compose = ["compose", "-f", str(root / "vector-database.yml")]
    prebuild = spool_enabled(environment) and not pinned
    if prebuild:
        # Build both the Worker (diagnosis-migrate) and RabbitMQ once. Start with
        # --no-build so up uses the image we just tested, even on an empty host.
        docker.run([*compose, "build"], cwd=root, timeout=1800)
    if spool_enabled(environment):
        source = verified_spool_mount(
            data,
            environment.get("ONCALL_WORKER_IMAGE") or DEFAULT_IMAGE,
            docker.run,
            configured=environment.get(SPOOL_PATH, ""),
        )
        environment[SPOOL_PATH] = docker.environment[SPOOL_PATH] = source
    if pinned:
        # Restart the exact release. A checkout may have newer migrations.
        docker.run(
            [
                *compose,
                "up",
                "-d",
                "--no-build",
                "--wait",
                "postgres",
                "rabbitmq",
                "etcd",
                "minio",
                "standalone",
            ],
            cwd=root,
            timeout=600,
        )
        docker.run(
            [
                *compose,
                "up",
                "-d",
                "--no-deps",
                "--no-build",
                "diagnosis-critical-worker",
                "diagnosis-default-worker",
                "remediation-worker",
                "outbox-publisher",
            ],
            cwd=root,
            timeout=180,
        )
    else:
        command = [*compose, "up", "-d", "--no-build" if prebuild else "--build"]
        if remove_orphans:
            command.append("--remove-orphans")
        docker.run(command, cwd=root, timeout=1800)


def main() -> int:
    """Developer launcher only. Let Compose load secrets from the project file."""
    root = Path.cwd()
    try:
        environment = {**read_env(root / ".env"), **os.environ}
        data = Path(environment.get("ONCALL_DATA_ROOT") or root)
        if not data.is_absolute():
            raise ValueError("ONCALL_DATA_ROOT must be absolute")
        # Avoid passing other .env fields to the Docker CLI. In particular,
        # Compose reads its credentials from the file, as in a direct launch.
        overrides = {SPOOL_PATH: str((data / "logs" / "cls-events").resolve())}
        docker = DockerRunner(environment=overrides, env_file=root / ".env")
        start_project_services(docker, root, data, environment, remove_orphans=True)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        print(
            "Local stack startup failed. Check .env, Docker Desktop, image availability "
            "the configured service catalog and logs/cls-events (python -m oncall_ops.spool_mount).",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
