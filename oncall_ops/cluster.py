"""Offline HA validation and Kubernetes rendering. Does not read .env or kubeconfig."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

PYTHON = "/app/.venv/bin/python"
POD = [PYTHON, "-m", "oncall_ops.pod"]
ZONE = "topology.kubernetes.io/zone"
HOST = "kubernetes.io/hostname"
POOL = {"kubernetes.io/os": "linux", "oncall.io/pool": "ha"}
APP = {"app.kubernetes.io/name": "oncall"}
COMPONENT = "app.kubernetes.io/component"
RELEASE = "app.kubernetes.io/version"
QUEUES = {
    "critical": "diagnosis.critical",
    "default": "diagnosis.default",
    "remediation": "remediation.control",
}
ROLES = {"api", "publisher", *QUEUES}
SIDECARS = {"api", "critical", "default"}
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DOMAIN = rf"{LABEL}(?:\.{LABEL})+"
API_KEYS = ["API_KEY", "ALERTMANAGER_WEBHOOK_TOKEN", "ADMIN_PASSWORD", "ADMIN_USERNAME"]
MODEL_KEYS = ["DASHSCOPE_API_KEY", "MCP_CLS_TOKEN", "LANGGRAPH_CHECKPOINT_DATABASE_URL"]


class Cluster(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    namespace: str
    release: str
    image: str
    runtimeSecret: str
    migrationSecret: str
    businessSourcesSecret: str | None = None
    capacityReadProof: bool = False
    catalogConfigMap: str
    uploadsClaim: str
    publicHost: str
    milvusHost: str
    managementURL: str
    prometheusURL: str
    clsURL: str
    replicas: dict[str, int]
    failureDomains: dict[str, list[str]]

    @model_validator(mode="after")
    def validate_fields(self):
        if self.capacityReadProof and not self.publicHost.startswith(("staging.", "preprod.")):
            raise ValueError("API probe identity is restricted to preproduction")
        for value in [
            self.namespace,
            self.release,
            self.runtimeSecret,
            self.migrationSecret,
            self.catalogConfigMap,
            self.uploadsClaim,
        ]:
            if not re.fullmatch(LABEL, value):
                raise ValueError("Invalid DNS label")
        if len(self.release) > 40 or self.runtimeSecret == self.migrationSecret:
            raise ValueError("Invalid release or migration identity")
        if self.businessSourcesSecret is not None and (
            not re.fullmatch(LABEL, self.businessSourcesSecret)
            or self.businessSourcesSecret in {self.runtimeSecret, self.migrationSecret}
        ):
            raise ValueError("An independent Secret name is required for business sources")
        image = re.fullmatch(
            rf"{DOMAIN}(?::(?P<port>[1-9][0-9]{{0,4}}))?(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+@sha256:[0-9a-f]{{64}}",
            self.image,
        )
        if not image:
            raise ValueError("Private registry and immutable SHA256 image required")
        if image["port"] and int(image["port"]) > 65535:
            raise ValueError("Invalid registry port")
        for value in (self.publicHost, self.milvusHost):
            if not re.fullmatch(DOMAIN, value) or not value[-1].isalpha():
                raise ValueError("DNS hostname required")
        for value in (self.prometheusURL, self.managementURL, self.clsURL):
            if not re.fullmatch(
                rf"https://{DOMAIN}(?::[1-9][0-9]{{0,4}})?(?:/[a-zA-Z0-9_-]+)*", value
            ):
                raise ValueError("HTTPS DNS endpoint required, without credentials or query")
            if not urlsplit(value).hostname[-1].isalpha() or (urlsplit(value).port or 443) > 65535:
                raise ValueError("Invalid endpoint")
        if self.replicas.keys() != ROLES or any(not 2 <= n <= 30 for n in self.replicas.values()):
            raise ValueError("All five roles must have 2–30 replicas")
        required = {"postgresql": 3, "rabbitmq": 3, "milvus": 3, "uploads": 2, "cls": 2}
        if self.failureDomains.keys() != required.keys():
            raise ValueError("Declare external failure domains")
        for name, n in required.items():
            zones = self.failureDomains[name]
            if (
                len(set(zones)) != len(zones)
                or len(zones) < n
                or not all(re.fullmatch(LABEL, z) for z in zones)
            ):
                raise ValueError("External service lacks independent failure domains")
        return self


def ready(item):
    return any(
        x.get("type") == "Ready" and x.get("status") == "True"
        for x in item.get("status", {}).get("conditions", [])
    )


def preflight(config: Cluster, inventory: dict) -> dict:
    """Conservative placement check for a normal surge or loss of one zone."""
    if inventory["kind"] not in {"List", "NodeList"}:
        raise ValueError("Expected NodeList")
    zones = Counter()
    hosts = {}
    for node in inventory["items"]:
        spec = node.get("spec", {})
        labels = node["metadata"]["labels"]
        if (
            not POOL.items() <= labels.items()
            or not ready(node)
            or spec.get("unschedulable")
            or node["metadata"].get("deletionTimestamp")
            or any(t["effect"] in {"NoSchedule", "NoExecute"} for t in spec.get("taints", []))
        ):
            continue
        host, zone = labels[HOST], labels[ZONE]
        if not host or not zone or host in hosts:
            raise ValueError("Duplicate or missing hostname/zone label")
        hosts[host] = zone
        zones[zone] += 1
    if len(zones) < 3:
        raise ValueError("At least three schedulable zones required")

    def fits(capacity, count):
        # With maxSkew=1 every zone gets floor(n/z), then one more in n%z zones.
        base, remainder = divmod(count, len(capacity))
        return min(capacity) >= base and sum(n > base for n in capacity) >= remainder

    largest = max(config.replicas.values())
    if not fits(list(zones.values()), largest + 1):
        raise ValueError("Insufficient hosts for zero-unavailable surge")
    for lost in zones:
        if not fits([n for zone, n in zones.items() if zone != lost], largest):
            raise ValueError("Insufficient hosts after zone loss")
    return dict(zones)


def audit(config, inventory, pods):
    """Check actual Ready placements after rollout using two saved JSON files."""
    nodes = {
        node["metadata"]["name"]: node["metadata"]["labels"]
        for node in inventory["items"]
        if ready(node)
    }
    placed = {role: {} for role in ROLES}
    for pod in pods["items"]:
        meta = pod["metadata"]
        labels = meta.get("labels", {})
        role = labels.get(COMPONENT)
        if (
            meta["namespace"] != config.namespace
            or not APP.items() <= labels.items()
            or role not in ROLES
        ):
            continue
        if meta.get("deletionTimestamp"):
            continue
        spec = pod["spec"]
        if role in SIDECARS:
            monitors = [c for c in spec.get("initContainers", []) if c["name"] == "monitor"]
            if (
                len(monitors) != 1
                or monitors[0].get("restartPolicy") != "Always"
                or monitors[0]["image"] != config.image
            ):
                raise ValueError("Missing or outdated monitor sidecar")
        if (
            not ready(pod)
            or labels.get(RELEASE) != config.release
            or not any(c["name"] == role for c in spec["containers"])
            or any(c["image"] != config.image for c in spec["containers"])
        ):
            raise ValueError("Unready or mixed revisions")
        node = nodes[spec["nodeName"]]
        if node[HOST] in placed[role] or not POOL.items() <= node.items():
            raise ValueError("Unexpected or duplicate workload host")
        placed[role][node[HOST]] = node[ZONE]
    for role, hosts in placed.items():
        if len(hosts) != config.replicas[role] or len(set(hosts.values())) < 2:
            raise ValueError("Missing replicas or shared failure domain")
    return placed


def inspect_probe(action, period=10, failures=3):
    return {
        "exec": {"command": [*POD, action]},
        "periodSeconds": period,
        "timeoutSeconds": 7,
        "failureThreshold": failures,
    }


def container(cfg, role):
    values = {
        "DATABASE_AUTO_CREATE": "false",
        "REMEDIATION_MODE": "dry_run",
        "REMEDIATION_ADAPTER": "dry_run",
        "PYTHONDONTWRITEBYTECODE": "1",
        "HOME": "/tmp",
        "ONCALL_POD_STATE": "/tmp",
        "SERVICE_CATALOG_PATH": "/etc/oncall/service_catalog.json",
    }
    keys = []
    if role in {"api", "bootstrap"}:
        values.update(
            HOST="0.0.0.0",
            AUTH_ENABLED="true",
            WEB_LOGIN_ENABLED="true",
            TEAM_ISOLATION_ENABLED="true",
            ORGANIZATION_PATH="/etc/teams/organization.json",
            SESSION_COOKIE_SECURE="true",
            TRUSTED_HOSTS=f"127.0.0.1,localhost,{cfg.publicHost},oncall-api",
            ONCALL_DRAIN_FILE="/tmp/drain",
            RABBITMQ_MANAGEMENT_URL=cfg.managementURL,
        )
        keys.extend(API_KEYS)
        if role == "api":
            keys.extend(["RABBITMQ_DEFAULT_USER", "RABBITMQ_DEFAULT_PASS"])
    if role in SIDECARS or role == "bootstrap":
        values.update(
            MILVUS_HOST=cfg.milvusHost,
            LANGGRAPH_CHECKPOINT_ENABLED="true",
            SHARED_MODEL_QUOTA_ENABLED="true",
            MCP_CLS_URL=cfg.clsURL,
            MCP_MONITOR_URL="http://127.0.0.1:8004/mcp",
        )
        if role != "bootstrap":
            keys.extend(MODEL_KEYS)
        else:
            keys.append("LANGGRAPH_CHECKPOINT_DATABASE_URL")
    if role in {*QUEUES, "publisher", "queues"}:
        keys.append("CELERY_BROKER_URL")
    if role not in {"monitor", "queues"}:
        keys.append("DATABASE_URL")
    # API SLO panels and the local alert tool query Prometheus directly.
    # The loopback MCP endpoint only handles the monitor server's tool calls.
    if role in SIDECARS or role == "monitor":
        values["PROMETHEUS_BASE_URL"] = cfg.prometheusURL
    secret = cfg.migrationSecret if role == "migrate" else cfg.runtimeSecret
    mounts = [
        {"name": "monitor-logs" if role == "monitor" else "logs", "mountPath": "/app/logs"},
        {"name": "monitor-tmp" if role == "monitor" else "tmp", "mountPath": "/tmp"},
        {"name": "catalog", "mountPath": "/etc/oncall", "readOnly": True},
    ]
    if role in {"api", "bootstrap"}:
        mounts.append({"name": "teams", "mountPath": "/etc/teams", "readOnly": True})
    if role == "api":
        mounts.append({"name": "uploads", "mountPath": "/app/uploads"})
        if cfg.capacityReadProof:
            values["ONCALL_PROBE_RELEASE"] = cfg.release
        if cfg.businessSourcesSecret:
            values["BUSINESS_SOURCES_PATH"] = "/etc/oncall-sources/business_sources.json"
            mounts.append(
                {"name": "business-sources", "mountPath": "/etc/oncall-sources", "readOnly": True}
            )
    item = {
        "name": role,
        "image": cfg.image,
        "env": [{"name": k, "value": v} for k, v in values.items()]
        + [
            {"name": key, "valueFrom": {"secretKeyRef": {"name": secret, "key": key}}}
            for key in keys
        ],
        "resources": {
            "requests": {"cpu": "250m", "memory": "512Mi"},
            "limits": {"cpu": "2", "memory": "2Gi"},
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "volumeMounts": mounts,
    }
    if role == "api":
        live = {
            "httpGet": {
                "path": "/live",
                "port": 9900,
                "httpHeaders": [{"name": "Host", "value": "127.0.0.1"}],
            },
            "timeoutSeconds": 3,
            "periodSeconds": 10,
            "failureThreshold": 5,
        }
        if cfg.capacityReadProof:
            item["env"].append(
                {
                    "name": "ONCALL_PROBE_POD_UID",
                    "valueFrom": {"fieldRef": {"fieldPath": "metadata.uid"}},
                }
            )
        item.update(
            command=[*POD, "serve"],
            ports=[{"containerPort": 9900, "name": "http"}],
            startupProbe={**live, "failureThreshold": 30},
            livenessProbe=live,
            readinessProbe=inspect_probe("api", 5, 2),
            lifecycle={"preStop": {"exec": {"command": [*POD, "drain"]}}},
        )
    elif role == "monitor":
        item.update(
            command=[PYTHON, "-m", "mcp_servers.monitor_server"],
            restartPolicy="Always",
            startupProbe=inspect_probe("monitor", 5, 36),
            readinessProbe=inspect_probe("monitor"),
            livenessProbe=inspect_probe("monitor", 15, 5),
        )
    elif role == "publisher":
        item.update(
            command=[PYTHON, "-m", "app.workers.outbox_publisher"],
            readinessProbe=inspect_probe("publisher"),
            startupProbe=inspect_probe("publisher-live", 10, 36),
            livenessProbe=inspect_probe("publisher-live", 30, 4),
        )
    elif role in QUEUES:
        module = "remediation_celery_app" if role == "remediation" else "celery_app"
        item.update(
            command=[
                PYTHON,
                "-m",
                "celery",
                "-A",
                f"app.{module}:celery_app",
                "worker",
                "--pool=prefork",
                "--concurrency=1",
                "--prefetch-multiplier=1",
                "--include=oncall_ops.worker_health",
                "--events",
                "--loglevel=INFO",
                "--hostname=" + role + "@%h",
                "--queues=" + QUEUES[role],
            ],
            startupProbe=inspect_probe("worker", 10, 36),
            readinessProbe=inspect_probe("worker"),
            livenessProbe=inspect_probe("worker-live", 30, 4),
        )
    else:
        item["command"] = {
            "migrate": [PYTHON, "-m", "alembic", "upgrade", "head"],
            "queues": [PYTHON, "-m", "app.workers.queue_bootstrap"],
            "bootstrap": [*POD, "bootstrap"],
        }[role]
    return item


def pod_template(cfg, role, labels):
    volumes = [
        {"name": "tmp", "emptyDir": {"sizeLimit": "1Gi"}},
        {"name": "logs", "emptyDir": {"sizeLimit": "2Gi"}},
        {
            "name": "catalog",
            "configMap": {
                "name": cfg.catalogConfigMap,
                "items": [{"key": "service_catalog.json", "path": "service_catalog.json"}],
            },
        },
    ]
    if role in {"api", "bootstrap"}:
        volumes.append(
            {
                "name": "teams",
                "secret": {
                    "secretName": cfg.runtimeSecret,
                    "items": [{"key": "organization.json", "path": "organization.json"}],
                },
            }
        )
    if role == "api":
        volumes.append(
            {"name": "uploads", "persistentVolumeClaim": {"claimName": cfg.uploadsClaim}}
        )
        if cfg.businessSourcesSecret:
            volumes.append(
                {
                    "name": "business-sources",
                    "secret": {"secretName": cfg.businessSourcesSecret, "defaultMode": 0o440},
                }
            )
    spec = {
        "nodeSelector": POOL,
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": 10001,
            "runAsGroup": 10001,
            "fsGroup": 10001,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "volumes": volumes,
        "containers": [container(cfg, role)],
        "terminationGracePeriodSeconds": 1920 if role in QUEUES else 200,
    }
    if role == "bootstrap":
        spec.update(
            restartPolicy="Never",
            initContainers=[container(cfg, "migrate"), container(cfg, "queues")],
        )
    else:
        selector = {"matchLabels": labels}
        spec.update(
            affinity={
                "podAntiAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": [
                        {"labelSelector": selector, "topologyKey": HOST}
                    ]
                }
            },
            topologySpreadConstraints=[
                {
                    "topologyKey": ZONE,
                    "maxSkew": 1,
                    "minDomains": 2,
                    "whenUnsatisfiable": "DoNotSchedule",
                    "nodeTaintsPolicy": "Honor",
                    "labelSelector": selector,
                }
            ],
        )
        if role in SIDECARS:
            volumes.extend(
                [
                    {"name": "monitor-tmp", "emptyDir": {"sizeLimit": "256Mi"}},
                    {"name": "monitor-logs", "emptyDir": {"sizeLimit": "256Mi"}},
                ]
            )
            spec["initContainers"] = [container(cfg, "monitor")]
    return {"metadata": {"labels": {**labels, RELEASE: cfg.release}}, "spec": spec}


def render(cfg, stage):
    def resource(version, kind, name, labels, spec):
        return {
            "apiVersion": version,
            "kind": kind,
            "metadata": {"name": name, "namespace": cfg.namespace, "labels": labels},
            "spec": spec,
        }

    items = []
    if stage == "bootstrap":
        labels = {**APP, COMPONENT: "bootstrap"}
        items.append(
            resource(
                "batch/v1",
                "Job",
                "oncall-bootstrap-" + cfg.release,
                labels,
                {
                    "template": pod_template(cfg, "bootstrap", labels),
                    "backoffLimit": 1,
                    "activeDeadlineSeconds": 900,
                },
            )
        )
    elif stage == "runtime":
        for role, count in sorted(cfg.replicas.items()):
            name = "oncall-" + role
            labels = {**APP, COMPONENT: role}
            selector = {"matchLabels": labels}
            items.append(
                resource(
                    "policy/v1",
                    "PodDisruptionBudget",
                    name,
                    labels,
                    {"minAvailable": count - 1, "selector": selector},
                )
            )
            items.append(
                resource(
                    "apps/v1",
                    "Deployment",
                    name,
                    labels,
                    {
                        "replicas": count,
                        "minReadySeconds": 15,
                        "progressDeadlineSeconds": 2700,
                        "revisionHistoryLimit": 5,
                        "selector": selector,
                        "strategy": {
                            "type": "RollingUpdate",
                            "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0},
                        },
                        "template": pod_template(cfg, role, labels),
                    },
                )
            )
            if role == "api":
                items.append(
                    resource(
                        "v1",
                        "Service",
                        name,
                        labels,
                        {
                            "selector": labels,
                            "ports": [{"port": 9900, "targetPort": "http", "name": "http"}],
                        },
                    )
                )
    else:
        raise ValueError("Unexpected stage")
    return {"apiVersion": "v1", "kind": "List", "items": items}


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Repeated JSON key")
    return result


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "render", "audit"))
    parser.add_argument("config", type=Path)
    parser.add_argument("nodes", type=Path)
    parser.add_argument("--pods", type=Path)
    parser.add_argument("--stage", choices=("bootstrap", "runtime"))
    parser.add_argument("--out", type=Path)
    parser.add_argument(
        "--preview", action="store_true", help="Allow non-deployable example values"
    )
    args = parser.parse_args(argv)
    try:
        cfg = Cluster.model_validate(read(args.config))
        inventory = read(args.nodes)
        zones = preflight(cfg, inventory)
        if not args.preview and (
            ".invalid" in cfg.model_dump_json() or cfg.image.endswith("0" * 64)
        ):
            raise ValueError("Replace sample values before deployment")
        if args.action == "audit":
            if not args.pods:
                parser.error("audit requires --pods")
            result = audit(cfg, inventory, read(args.pods))
        elif args.action == "render":
            if not args.stage:
                parser.error("render requires --stage")
            result = render(cfg, args.stage)
        else:
            result = {
                "schedulableHosts": zones,
                "preview": args.preview,
                "scope": "offline placement only, no credentials or dependencies checked",
            }
        payload = json.dumps(result, indent=2) + "\n"
        if args.out:
            with args.out.open("x", encoding="utf-8") as output:
                output.write(payload)
        else:
            sys.stdout.write(payload)
    except ValidationError as exc:
        for issue in exc.errors(include_input=False, include_url=False):
            print("Cluster configuration:", issue["msg"], file=sys.stderr)
        return 2
    except (OSError, TypeError, KeyError, AttributeError, ValueError, RecursionError) as exc:
        message = str(exc) if type(exc) is ValueError else type(exc).__name__
        print("Preflight failed:", message, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
