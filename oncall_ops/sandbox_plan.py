"""Ephemeral Docker Compose plan for a disposable, private integration test.

No connection strings, service addresses or credentials are taken from deployment settings.
"""

from __future__ import annotations

import json
import secrets
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from app.services.business_sources import load_sources
from app.services.catalog_schema import load_catalog
from oncall_ops.fleet_engine import Schedule
from oncall_ops.onboarding import sender

BASE = "python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76"
POSTGRES = (
    "postgres:16-alpine@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93"
)
BROKER = "rabbitmq:4.1-management-alpine@sha256:b586ea9784425774ac56f3d4919e4f723edb3287ef8a6c4c8f0df8fe569747c3"
MONITOR = "prom/prometheus@sha256:5ce7540c3c00ef4ab0c9d2c995c6a5b9c421f44b4a115d97a2c7af3b1c21cbb0"
ALERTS = "prom/alertmanager@sha256:e9733bafb1bdef9b00e25a21f8f99dc26a22224bf16641ad754d1649f4c3357a"
ORIGINS = ("staging.first.oncall.test", "staging.second.oncall.test")
SCHEDULE = Schedule(
    rate=2, seconds=10, workers=3, warmup=2, timeout_ms=3000, p95_ms=500, minimum=10, withdraw=1
)
SOURCE = "staging-local"
RULE = "CheckoutUnavailable"
METRIC = 'oncall_sandbox_ready{job="checkout"}'
RELEASE = "docker-local-v1"


def certificates():
    """Ephemeral private CA and separate server certificates, all discarded with the lab."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    def name(label):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, label)])

    ca_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    issuer = name("Temporary OnCall lab")
    base = (
        x509.CertificateBuilder()
        .issuer_name(issuer)
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=1))
    )
    ca = (
        base.subject_name(issuer)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    certs = []
    for host in ORIGINS:
        private = ec.generate_private_key(ec.SECP256R1())
        cert = (
            base.subject_name(name(host))
            .public_key(private.public_key())
            .serial_number(x509.random_serial_number())
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        certs.append(
            {
                "LAB_CERT": cert.public_bytes(pem).decode(),
                "LAB_KEY": private.private_bytes(
                    pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
                ).decode(),
            }
        )
    return ca.public_bytes(pem).decode(), certs


def registry(temp: Path):
    catalog = {
        "services": {
            "checkout": {
                "owner": "isolated-lab",
                "alert_rules": [RULE],
                "metrics": {"up": METRIC},
                "runbook": ["Inspect the isolated checkout endpoint"],
                "slo": {"target_percent": 99.0},
                "cls": {"region": "local", "topic_id": "disabled-isolated-lab"},
            }
        }
    }
    raw = {
        "sources": {
            SOURCE: {
                "environment": "staging",
                "mode": "live",
                "token_files": ["/runtime/receiver.token"],
                "services": ["checkout"],
            }
        }
    }
    c, r = temp / "catalog.json", temp / "sources.json"
    c.write_text(json.dumps(catalog), encoding="utf8")
    r.write_text(json.dumps(raw), encoding="utf8")
    route = load_sources(r, load_catalog(c), check_tokens=False)[SOURCE]
    return route, json.dumps(catalog), json.dumps(raw)


def monitors(route, ca, bearer):
    am = sender(route, "https://" + ORIGINS[0], "/runtime/sender.token")
    am["route"].update(group_interval="2s", group_wait="1s")
    am["receivers"][1]["webhook_configs"][0]["http_config"]["tls_config"] = {
        "ca_file": "/runtime/root.pem"
    }
    rules = {
        "groups": [
            {
                "name": "local",
                "rules": [
                    {
                        "alert": RULE,
                        "expr": METRIC + " == 0",
                        "for": "2s",
                        "labels": {
                            "service": "checkout",
                            "severity": "warning",
                            "oncall_route": "diagnosis",
                            "environment": "staging",
                        },
                    }
                ],
            }
        ]
    }
    prometheus = {
        "global": {"scrape_interval": "1s", "evaluation_interval": "1s", "scrape_timeout": "800ms"},
        "rule_files": ["/runtime/alert.rules.yml"],
        "scrape_configs": [
            {"job_name": "checkout", "static_configs": [{"targets": ["checkout:9100"]}]}
        ],
        "alerting": {"alertmanagers": [{"static_configs": [{"targets": ["alertmanager:9093"]}]}]},
    }
    return {
        "prometheus": {
            "image": MONITOR,
            "environment": {"SPEC": json.dumps(prometheus), "RULES": json.dumps(rules)},
            "entrypoint": [
                "/bin/sh",
                "-ec",
                'printf "%s" "$$SPEC" >/runtime/config.yml && printf "%s" "$$RULES" >/runtime/alert.rules.yml && exec /bin/prometheus --config.file=/runtime/config.yml --storage.tsdb.path=/prometheus --storage.tsdb.retention.time=1h',
            ],
            "tmpfs": [
                "/runtime:uid=65534,gid=65534,mode=0700",
                "/prometheus:uid=65534,gid=65534,mode=0700",
            ],
        },
        "alertmanager": {
            "image": ALERTS,
            "environment": {"SPEC": json.dumps(am), "CA": ca, "TOKEN": bearer},
            "entrypoint": [
                "/bin/sh",
                "-ec",
                'umask 077 && printf "%s" "$$SPEC" >/runtime/config.yml && printf "%s" "$$CA" >/runtime/root.pem && printf "%s" "$$TOKEN" >/runtime/sender.token && exec /bin/alertmanager --config.file=/runtime/config.yml --storage.path=/alertmanager --cluster.listen-address=',
            ],
            "tmpfs": [
                "/runtime:uid=65534,gid=65534,mode=0700",
                "/alertmanager:uid=65534,gid=65534,mode=0700",
            ],
        },
    }


def build(temp: Path, image: str):
    ca, pairs = certificates()
    route, catalog, sources = registry(temp)
    db, broker, source, key, control, marker, token = [secrets.token_hex(32) for _ in range(7)]
    uids = [str(uuid4()) for _ in ORIGINS]
    basic = {
        "LAB_MODE": "private-container-v1",
        "ONCALL_DATA_ROOT": "/runtime",
        "TMPDIR": "/runtime",
        "HOME": "/runtime",
        "ONCALL_CONFIG_ROOT": "/runtime",
        "AUTH_ENABLED": "true",
        "DATABASE_AUTO_CREATE": "false",
        "LANGGRAPH_CHECKPOINT_ENABLED": "false",
        "USAGE_DATA_ORIGIN": "evaluation",
        "REMEDIATION_MODE": "off",
        "REMEDIATION_ADAPTER": "dry_run",
        "CLS_LOG_SPOOL_ENABLED": "false",
        "SERVICE_CATALOG_PATH": "/runtime/catalog.json",
        "LAB_CATALOG": catalog,
    }
    db_env = {"DATABASE_URL": f"postgresql+asyncpg://isolated:{db}@postgres:5432/oncall_sandbox"}
    broker_env = {"CELERY_BROKER_URL": f"amqp://isolated:{broker}@rabbitmq:5672//"}
    registry_env = {"BUSINESS_SOURCES_PATH": "/runtime/sources.json", "LAB_SOURCES": sources}

    def workload(name, env):
        return {
            "image": image,
            "user": "10001:10001",
            "init": True,
            "read_only": True,
            "entrypoint": ["python", "-B", "/lab/sandbox_runtime.py", name],
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "tmpfs": ["/runtime:size=96m,uid=10001,gid=10001,mode=0700"],
            "environment": {**basic, **env},
        }

    services = {
        "postgres": {
            "image": POSTGRES,
            "environment": {
                "POSTGRES_DB": "oncall_sandbox",
                "POSTGRES_USER": "isolated",
                "POSTGRES_PASSWORD": db,
                "PGDATA": "/var/lib/postgresql/data/pg",
            },
            "healthcheck": {
                "test": ["CMD", "pg_isready", "-U", "isolated", "-d", "oncall_sandbox"],
                "interval": "2s",
                "timeout": "3s",
                "retries": 45,
            },
            "tmpfs": ["/var/lib/postgresql/data:size=320m"],
        },
        "rabbitmq": {
            "image": BROKER,
            "hostname": "rabbitmq",
            "environment": {
                "RABBITMQ_DEFAULT_USER": "isolated",
                "RABBITMQ_DEFAULT_PASS": broker,
                "RABBITMQ_SERVER_ADDITIONAL_ERL_ARGS": "+S 2:2",
            },
            "healthcheck": {
                "test": [
                    "CMD-SHELL",
                    "test -s /var/lib/rabbitmq/.erlang.cookie && exec su-exec rabbitmq rabbitmq-diagnostics -q ping",
                ],
                "interval": "5s",
                "timeout": "12s",
                "retries": 22,
            },
            "tmpfs": ["/var/lib/rabbitmq:size=160m"],
        },
        "init": workload("init", {**db_env, **broker_env}),
        "publisher": workload("publisher", {**db_env, **broker_env}),
        "consumer": workload(
            "consumer", {**db_env, **broker_env, "DASHSCOPE_API_KEY": "unused-sandbox-model"}
        ),
        "checkout": workload("checkout", {"LAB_CONTROL": control}),
        "driver": workload(
            "driver",
            {
                **db_env,
                **registry_env,
                "LAB_CONTROL": control,
                "LAB_CA": ca,
                "LAB_RELEASE": RELEASE,
                "LAB_UIDS": json.dumps(uids),
                "LAB_MARKER": marker,
                "LAB_READER": token,
                "LAB_PLAN": json.dumps(asdict(SCHEDULE)),
            },
        ),
        **monitors(route, ca, source),
    }
    for i, host in enumerate(ORIGINS):
        api = workload(
            "api",
            {
                **db_env,
                **registry_env,
                **pairs[i],
                "ONCALL_PROBE_RELEASE": RELEASE,
                "ONCALL_PROBE_POD_UID": uids[i],
                "API_KEY": key,
                "ALERTMANAGER_WEBHOOK_TOKEN": secrets.token_hex(32),
                "LAB_SENDER": source,
                "LAB_MARKER": marker,
                "LAB_READER": token,
                "DASHSCOPE_API_KEY": "unused-sandbox-model",
            },
        )
        api["networks"] = {"lab": {"aliases": [host]}}
        api["sysctls"] = {"net.ipv4.ip_unprivileged_port_start": "0"}
        services["api" + str(i + 1)] = api
    for service in services.values():
        service.setdefault("networks", ["lab"])
        service["pull_policy"] = "never"
        service["restart"] = "no"
        service["logging"] = {"driver": "json-file", "options": {"max-size": "2m", "max-file": "1"}}
    return {"networks": {"lab": {"internal": True}}, "services": services}
