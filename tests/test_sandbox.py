"""The optional Docker path has its own test scope, credentials and confined build context."""

import json

import pytest
from cryptography import x509

from oncall_ops import sandbox as tool, sandbox_plan as plan
from oncall_ops.fleet_engine import CONTAINERS, base_report, valid_container_cycle
from oncall_ops.fleet_targets import Halt


def test_container_spec_is_private_and_has_no_host_mounts(tmp_path, monkeypatch):
    for key in (
        "API_KEY",
        "DATABASE_URL",
        "ADMIN_PASSWORD",
        "ONCALL_FLEET_TOKEN",
        "CELERY_BROKER_URL",
    ):
        monkeypatch.setenv(key, "must-not-enter-the-drill")
    spec = plan.build(tmp_path, "local:test")
    assert "must-not-enter" not in json.dumps(spec)
    assert spec["networks"] == {"lab": {"internal": True}}
    services = spec["services"]
    for service in services.values():
        assert not {
            "ports",
            "volumes",
            "network_mode",
            "privileged",
            "devices",
            "env_file",
        }.intersection(service)
        assert list(service["networks"]) == ["lab"] and service["pull_policy"] == "never"
        assert service["image"] == "local:test" or "@sha256:" in service["image"]
        if service["image"] == "local:test":
            assert service["cap_drop"] == ["ALL"] and service["read_only"]
            assert service["environment"]["REMEDIATION_MODE"] == "off"
    driver = services["driver"]["environment"]
    assert not {"API_KEY", "LAB_SENDER", "CELERY_BROKER_URL", "LAB_KEY"}.intersection(driver)
    assert len(set(json.loads(driver["LAB_UIDS"]))) == 2
    assert services["alertmanager"]["environment"]["CA"] == driver["LAB_CA"]
    assert services["api1"]["environment"]["LAB_KEY"] != services["api2"]["environment"]["LAB_KEY"]
    for i, host in enumerate(plan.ORIGINS, 1):
        env = services[f"api{i}"]["environment"]
        assert env["LAB_SENDER"] == services["alertmanager"]["environment"]["TOKEN"]
        assert env["LAB_READER"] == driver["LAB_READER"] != env["LAB_SENDER"]
        cert = x509.load_pem_x509_certificate(env["LAB_CERT"].encode())
        assert cert.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value.get_values_for_type(x509.DNSName) == [host]
    assert json.loads(services["alertmanager"]["environment"]["SPEC"])["receivers"][1][
        "webhook_configs"
    ][0]["send_resolved"]


@pytest.mark.parametrize(
    "uri",
    [
        "tcp://localhost:2375",
        "ssh://online.invalid",
        "unix:///tmp/dev.sock",
        "npipe:////remote/pipe/docker_engine",
        "",
    ],
)
def test_remote_context_fails_before_any_mutations(tmp_path, uri, monkeypatch):
    lab = tool.Lab("untrusted", tmp_path)
    calls = []

    def cli(*args):
        calls.append(args)
        return uri

    monkeypatch.setattr(lab, "cli", cli)
    with pytest.raises(Halt, match="local_only"):
        lab.verify()
    assert len(calls) == 1 and calls[0][:2] == ("context", "inspect")


def test_source_allowlist_and_build_manifest(tmp_path, monkeypatch):
    assert tool.local_endpoint("npipe:////./pipe/dockerDesktopLinuxEngine")
    assert tool.local_endpoint("unix:///var/run/docker.sock")

    def export(cmd, cwd, timeout):
        assert cmd[:2] == ["uv", "export"] and "--frozen" in cmd and "--offline" in cmd
        assert cwd.parent == tmp_path
        (tmp_path / "linux5.txt").write_text("dependencies", encoding="utf8")

    monkeypatch.setattr(tool, "run", export)
    target = tool.prepare(tmp_path)
    assert (target / "sandbox_runtime.py").is_file() and (target / "app/api/alerts.py").is_file()
    assert all(
        f.suffix == ".py" or f.name in ("Dockerfile", "alembic.ini", "requirements.txt")
        for f in target.rglob("*")
        if f.is_file()
    )
    assert not (target / "config").exists()
    assert not (target / ".env").exists()


def test_failed_or_partial_launch_always_attempts_cleanup(tmp_path, monkeypatch):
    path = tmp_path / "lab.json"
    closed = []

    def start(self, report):
        raise RuntimeError("discard_credential")

    def close(self):
        closed.append(True)

    monkeypatch.setattr(tool.Lab, "start", start)
    monkeypatch.setattr(tool.Lab, "close", close)
    argv = ["--confirm", "oncall-local", "--context", "default", "--out", str(path)]
    assert tool.main(argv) == 1 and closed == [True]
    result = json.loads(path.read_text(encoding="utf8"))
    assert (
        result["cleanup_verified"]
        and not result["passed"]
        and "discard_credential" not in str(result)
    )
    assert tool.main(argv) == 2 and closed == [True]


def test_container_results_need_paired_evidence_and_measured_namespaces():
    report = base_report(CONTAINERS, plan.SCHEDULE, tool.TOPOLOGY)
    report.update(
        step="complete",
        cleanup_verified=True,
        environment={
            "network_namespaces": 2,
            "internal_network": True,
            "tls_verified": True,
            "release": plan.RELEASE,
            "model": "metric_fixture",
        },
        cycle={
            "jobs": 1,
            "environment": "staging",
            "checkout_status": [200, 503, 200],
            "scrapes": [1, 0, 1],
            "published": 1,
            "completed": 1,
            "resolved": 1,
            "verified": 1,
            "attempts": 1,
            "excluded_as_exercise": True,
            "failure_to_complete_ms": 4450.4,
            "recovery_ms": 620.3,
        },
    )
    assert valid_container_cycle(report, tool.TOPOLOGY)
    assert not valid_container_cycle({**report, "step": "routing"}, tool.TOPOLOGY)
    for section, change in (
        ("cycle", {"jobs": 2}),
        ("cycle", {"verified": True}),
        ("cycle", {"scrapes": [True, False, True]}),
        ("cycle", {"recovery_ms": False}),
        ("environment", {"network_namespaces": 1}),
        ("cycle", {"excluded_as_exercise": False}),
        ("cycle", {"environment": "production"}),
        ("cycle", {"published": 0}),
        ("environment", {"tls_verified": False}),
    ):
        assert not valid_container_cycle(
            {**report, section: {**report[section], **change}}, tool.TOPOLOGY
        )
