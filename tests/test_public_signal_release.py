"""Opt-in release rehearsal on local, disposable infrastructure.

The deployment .env is neither required nor read. Images and uv dependencies
must already be available locally. Nothing connects to a remote model.
"""

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from public_signal_containers import local_docker, replay_environment

from oncall_ops.common import atomic_json, virtualenv_python
from oncall_ops.drill import DEFAULT_MINIO_IMAGE
from oncall_ops.releases import package_release, validate_release

ROOT = Path(__file__).resolve().parents[1]
IMAGES = {
    "postgres": "postgres:16.4-alpine",
    "rabbitmq": "ai-oncall-rabbitmq:4.1-hardened",
    "etcd": "quay.io/coreos/etcd:v3.5.18",
    "minio": DEFAULT_MINIO_IMAGE,
    "standalone": "milvusdb/milvus:v2.5.10",
}


def _install(folder):
    """Install only the locked release dependencies in a dedicated directory."""
    uv = shutil.which("uv")
    if not uv:
        pytest.fail("The release rehearsal requires uv")
    target = package_release(
        ROOT,
        folder,
        "release",
        catalog_path=ROOT / "config/service_catalog.example.json",
        environment={},
        python=sys.executable,
    )
    manifest = validate_release(target)
    assert not (target / ".env").exists() and not (target / ".runtime").exists()
    keys = {
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "TMPDIR",
        "COMSPEC",
        "LANG",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "PROGRAMDATA",
        "PROCESSOR_ARCHITECTURE",
        "PATHEXT",
        "PROGRAMFILES",
        "HOME",
        "XDG_CACHE_HOME",
        "UV_CACHE_DIR",
    }
    env = {k: v for k, v in os.environ.items() if k.upper() in keys}
    env.update(
        UV_PROJECT_ENVIRONMENT=str(target / ".venv"),
        UV_PYTHON_DOWNLOADS="never",
        UV_NO_PROGRESS="1",
        UV_OFFLINE="true",
        PYTHONUTF8="1",
    )
    result = subprocess.run(
        [uv, "sync", "--offline", "--frozen", "--no-dev", "--python", sys.executable],
        env=env,
        cwd=target,
        capture_output=True,
        timeout=420,
        check=False,
    )
    assert result.returncode == 0, (
        "Offline install failed. Populate the current-platform uv cache first."
    )
    assert virtualenv_python(target).is_file() and validate_release(target) == manifest
    return target, manifest


@contextmanager
def _stack(docker, directory, target):
    """Reuse cold-restore image, volume, loopback and owner checks."""
    owner = "oncall-public-" + uuid4().hex[:16]
    assert not docker.run(["ps", "-aq", "--filter", f"label=oncall.drill.owner={owner}"]).strip()
    images = {
        key: docker.run(["image", "inspect", "--format", "{{.Id}}", tag]).strip()
        for key, tag in IMAGES.items()
    }
    assert all(re.fullmatch("sha256:[a-f0-9]{64}", value) for value in images.values())
    pg, mq = secrets.token_hex(24), secrets.token_hex(24)
    credentials = {
        "POSTGRES_USER": "replay",
        "POSTGRES_DB": "signals",
        "POSTGRES_PASSWORD": pg,
        "RABBITMQ_DEFAULT_USER": "replay",
        "RABBITMQ_DEFAULT_PASS": mq,
        "MINIO_ACCESS_KEY": "replay_" + secrets.token_hex(5),
        "MINIO_SECRET_KEY": secrets.token_hex(20),
    }
    journal = {"owner": owner, "resources": [], "status": "creating"}
    path = directory / "ownership.json"
    atomic_json(path, journal)
    try:
        volumes = {name: f"{owner}-{name}-data" for name in images}
        for name in volumes.values():
            journal["resources"].append({"kind": "volume", "name": name})
            atomic_json(path, journal)
            docker.new_volume(name, owner)
        spec = docker.compose_spec(
            images, volumes, owner, credentials, rabbit_hostname=owner + "-broker"
        )
        spec["services"]["postgres"]["ports"] = ["127.0.0.1::5432"]
        spec["services"]["rabbitmq"]["ports"].append("127.0.0.1::5672")
        adapter, records = docker._compose_start(spec, owner, directory, credentials)
        ids = {item["service"]: item["id"] for item in records}
        assert set(ids) == set(images) and all(r["running"] for r in records)
        for identity in ids.values():
            label = docker.run(
                ["inspect", "--format", '{{index .Config.Labels "oncall.drill.owner"}}', identity]
            ).strip()
            assert label == owner

        def address(service, port):
            return "127.0.0.1:" + str(adapter._port(ids[service], port))

        env = replay_environment(
            target / "config/service_catalog.json",
            address("postgres", 5432),
            address("rabbitmq", 5672),
            pg,
            mq,
        )
        env.update(
            ONCALL_DATA_ROOT=str(directory),
            HOST="127.0.0.1",
            MILVUS_HOST="127.0.0.1",
            MILVUS_PORT=str(adapter._port(ids["standalone"], 19530)),
            RABBITMQ_MANAGEMENT_URL="http://" + address("rabbitmq", 15672),
            RABBITMQ_DEFAULT_USER="replay",
            RABBITMQ_DEFAULT_PASS=mq,
            LANGGRAPH_CHECKPOINT_ENABLED="true",
            PROMETHEUS_BASE_URL="http://127.0.0.1:1",
            MCP_CLS_URL="http://127.0.0.1:1/mcp",
            MCP_MONITOR_URL="http://127.0.0.1:1/mcp",
            AUTH_ENABLED="true",
            WEB_LOGIN_ENABLED="true",
            API_KEY=secrets.token_hex(32),
            ADMIN_USERNAME="rehearsal_admin",
            ADMIN_PASSWORD=secrets.token_hex(24),
            SESSION_COOKIE_SECURE="false",
        )
        yield env
    finally:
        journal = json.loads(path.read_bytes())
        assert journal["owner"] == owner
        assert all(entry["name"].startswith(owner + "-") for entry in journal["resources"])
        failures = docker.cleanup_owned(journal)
        assert not failures
        for kind in ("container", "volume", "network"):
            options = ["-a"] if kind == "container" else []
            remaining = docker.run(
                [
                    kind,
                    "ls",
                    *options,
                    "-q",
                    "--filter",
                    "label=oncall.drill.owner=" + owner,
                ]
            )
            assert not remaining.strip()
        atomic_json(path, {**journal, "status": "cleared"})


def _check_output(content, env):
    # Never put captured text or secret values into the assertion message.
    protected = (
        env["ADMIN_PASSWORD"],
        env["API_KEY"],
        env["ALERTMANAGER_WEBHOOK_TOKEN"],
        env["RABBITMQ_DEFAULT_PASS"],
        urlsplit(env["DATABASE_URL"]).password,
    )
    if any(secret and secret in content for secret in protected):
        pytest.fail("A test credential appeared in application output", pytrace=False)


def _run(script, target, directory, env):
    result = subprocess.run(
        [
            str(virtualenv_python(target)),
            "-I",
            "-B",
            "-X",
            "utf8",
            str(ROOT / "tests" / script),
            str(target),
        ],
        cwd=directory,
        env=env,
        capture_output=True,
        encoding="utf8",
        errors="replace",
        timeout=330,
        check=False,
    )
    _check_output(result.stdout, env)
    _check_output(result.stderr, env)
    if result.returncode:
        # Only emit the bounded, safe exception class and stack locations from the helper.
        safe = [
            line
            for line in result.stdout.splitlines()
            if re.fullmatch(r"[\w.]+ \[(?:\('[\w.<>-]+', \d+\)(?:, )?)*\]", line)
        ]
        pytest.fail(
            f"{script} failed ({result.returncode}): {safe[-1][:500] if safe else 'check service startup'}"
        )
    return result.stdout


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("ONCALL_DOCKER_TESTS") != "1",
    reason="Requires local release images and a populated offline uv cache",
)
def test_release_from_clean_install_to_authenticated_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPOSE_DISABLE_ENV_FILE", "1")
    docker = local_docker()
    # Keep the disposable environment outside pytest's retained history.
    with tempfile.TemporaryDirectory(prefix="oncall-published-") as directory:
        target, manifest = _install(Path(directory))
        with _stack(docker, tmp_path, target) as env:
            _run("public_signal_delivery.py", target, tmp_path, env)
            report = json.loads((tmp_path / "delivery.json").read_bytes())
            assert report == json.loads((target / "static/public-delivery-v1.json").read_bytes())
            assert report["model_calls"] == report["remaining"] == 0
            output = _run("public_signal_app.py", target, tmp_path, env)
            assert "release HTTP and worker lifecycle verified" in output
            for path in tmp_path.rglob("*.log"):
                _check_output(path.read_text(encoding="utf8", errors="replace"), env)
        assert validate_release(target) == manifest
