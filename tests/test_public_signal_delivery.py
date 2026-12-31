"""Real, local-only PostgreSQL/RabbitMQ/Celery replay. Requires preloaded images."""

import json
import os
import secrets
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

import pytest
from public_signal_containers import local_container, local_docker, replay_environment


@pytest.mark.integration
@pytest.mark.skipif(
    os.environ.get("ONCALL_DOCKER_TESTS") != "1",
    reason="Set ONCALL_DOCKER_TESTS=1 with local PostgreSQL/RabbitMQ images",
)
def test_authenticated_replay_survives_publisher_loss_after_broker_confirm(tmp_path):
    root = Path(__file__).resolve().parents[1]
    docker = local_docker()
    owner = uuid4().hex[:16]
    password, mq_password = secrets.token_hex(24), secrets.token_hex(24)
    with ExitStack() as stack:
        _, db = stack.enter_context(
            local_container(
                docker,
                owner,
                "db",
                "postgres:16.4-alpine",
                5432,
                {
                    "POSTGRES_USER": "replay",
                    "POSTGRES_PASSWORD": password,
                    "POSTGRES_DB": "signals",
                },
            )
        )
        _, broker = stack.enter_context(
            local_container(
                docker,
                owner,
                "mq",
                "ai-oncall-rabbitmq:4.1-hardened",
                5672,
                {"RABBITMQ_DEFAULT_USER": "replay", "RABBITMQ_DEFAULT_PASS": mq_password},
            )
        )
        # New interpreter and empty working directory: no application .env or
        # live singleton (database engine, model client, Celery app) can leak in.
        process = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-X",
                "utf8",
                str(root / "tests/public_signal_delivery.py"),
            ],
            cwd=tmp_path,
            env=replay_environment(
                root / "config/service_catalog.example.json", db, broker, password, mq_password
            ),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=240,
            check=False,
        )
        assert process.returncode == 0, f"Delivery exercise failed: {process.stdout[-800:]}"
        report = json.loads((tmp_path / "delivery.json").read_text(encoding="utf-8"))
        assert report["completed"] == report["cycles"] == 93
        assert report["notifications"] == 465
        assert report["published"] == report["reports"] == report["cycles"]
        assert report["broker_deliveries"] == report["cycles"] + 1
        assert report["duplicate_ignored"] == 1
        assert report["model_calls"] == report["remaining"] == 0
        assert 0 < report["recovery_first"] < report["cycles"]
        assert report["routes"] == {"critical": 27, "default": 66}
        assert report["reclaimed"] == 20
    leftovers = docker.run(["ps", "-aq", "--filter", f"label=oncall.replay.owner={owner}"])
    assert not leftovers.strip()
    reference = json.loads((root / "static/public-delivery-v1.json").read_bytes())
    assert reference == report
    print(json.dumps(report, sort_keys=True))
