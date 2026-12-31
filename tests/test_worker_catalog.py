"""Prove a release contains the catalog the Worker reads without other deployment files."""

import json
import os
import sys
from pathlib import Path

import pytest

from oncall_ops import cli
from oncall_ops.release_driver import ReleaseDriver
from oncall_ops.releases import ReleaseError, activate_release, package_release, validate_release
from oncall_ops.supervisor import ServiceSpec
from oncall_ops.worker_catalog import (
    CATALOG,
    CatalogError,
    check_active_catalog,
    check_image_catalog,
    check_workspace_catalog,
)


def checkout(tmp_path):
    root = tmp_path / "workspace"
    (root / "config").mkdir(parents=True)
    (root / "Dockerfile.worker").write_text("FROM scratch\n")
    (root / CATALOG).write_text('{"services":{"orders":{}}}', encoding="utf8")
    for filename in ("organization.json", "business_sources.json", "unrelated.json", ".env"):
        (root / "config" / filename).write_text("private-value")
    return root


def package(root, **kwargs):
    return package_release(
        root, root.parent / "releases", "test-v1", compatible_schemas=["schema1"], **kwargs
    )


def test_package_includes_only_immutable_catalog(tmp_path):
    root = checkout(tmp_path)
    release = package(root)
    metadata = validate_release(release)
    assert set(metadata["files"]) == {CATALOG, "Dockerfile.worker"}
    assert list((release / "config").iterdir()) == [release / CATALOG]
    assert check_active_catalog(metadata, root, {}) == metadata["files"][CATALOG]
    (root / CATALOG).write_text('{"services":{"changed":{}}}')
    with pytest.raises(CatalogError, match="differs"):
        check_active_catalog(metadata, root, {})
    (release / CATALOG).write_text('{"services":{"changed":{}}}')
    with pytest.raises(ReleaseError, match="integrity"):
        validate_release(release)


def test_release_forbids_untracked_configuration(tmp_path):
    release = package(checkout(tmp_path))
    (release / "config" / "other.json").write_text("unexpected")
    with pytest.raises(ReleaseError, match="integrity"):
        validate_release(release)


def test_cli_defaults_to_project_interpreter_for_platform(tmp_path, monkeypatch):
    root = checkout(tmp_path)
    (root / ".env").write_text("SERVICE_CATALOG_PATH=config/service_catalog.json\n")
    captured = []

    def package_probe(*args, **kwargs):
        captured.append(kwargs["python"])
        return tmp_path / "build"

    monkeypatch.setattr("oncall_ops.releases.package_release", package_probe)
    assert cli.main(["--root", str(root), "package", "--schema", "schema1", "--version", "test"]) == 0
    executable = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    assert captured == [str(root.resolve() / ".venv" / executable)]


def test_packaging_respects_external_api_catalog_even_with_a_different_checkout(
    tmp_path, monkeypatch, capsys
):
    root = checkout(tmp_path)
    config = tmp_path / "external"
    config.mkdir()
    external = config / "renamed.json"
    external.write_text('{"services":{"external":{"owner":"ops"}}}', encoding="utf8")
    (config / ".env").write_text(
        "SERVICE_CATALOG_PATH=renamed.json\nAPI_KEY=private-value\n", encoding="utf8"
    )
    monkeypatch.delenv("SERVICE_CATALOG_PATH", raising=False)
    assert (
        cli.main(
            [
                "--root",
                str(root),
                "--config-root",
                str(config),
                "--python",
                sys.executable,
                "package",
                "--schema",
                "schema1",
                "--version",
                "fixture",
            ]
        )
        == 0
    )
    text = capsys.readouterr().out
    assert "private-value" not in text
    release = Path(json.loads(text)["release"])
    assert (release / CATALOG).read_bytes() == external.read_bytes()
    assert sorted(p.name for p in (release / "config").iterdir()) == ["service_catalog.json"]
    manifest = validate_release(release)
    assert check_active_catalog(manifest, config, {"SERVICE_CATALOG_PATH": str(external)})


@pytest.mark.parametrize(
    "bad",
    [
        None,
        '{"services":{"a":{"depends_on":["missing"]}}}',
        '{"services":{"a":{},"a":{}}}',
        '{"services":{"a":{"remediation":{"authorization":"private-value"}}}}',
        '{"services":{"a":{"runbook":["Authorization: Bearer private-value"]}}}',
        '{"services":{"a":{"runbook":["temporary private-value"]}}}',
        '{"services":{"a":{"cls":{"topic_id":"a","region":"aa","secret_id":"private-value"}}}}',
        '{"organization":{}}',
        '{"services":{},"credentials":"private-value"}',
        "x" * (2 * 1024 * 1024 + 1),
    ],
    ids=[
        "missing",
        "bad-links",
        "duplicate",
        "nested-key",
        "bearer",
        "known-value",
        "nested-id",
        "wrong-file",
        "extra-field",
        "too-large",
    ],
)
def test_invalid_or_confidential_catalog_is_not_published(tmp_path, bad):
    root = checkout(tmp_path)
    p = root / CATALOG
    if bad is None:
        p.unlink()
    else:
        p.write_text(bad, encoding="utf-8")
    with pytest.raises(ReleaseError, match="catalog") as exc:
        package(root, environment={"API_KEY": "private-value"})
    assert "private-value" not in str(exc.value)
    assert not list((tmp_path / "releases").iterdir())


def test_catalog_scans_decoded_values_and_allows_token_service_names(tmp_path):
    root = checkout(tmp_path)
    secret = 'quote"and\\slash-token'
    (root / CATALOG).write_text(json.dumps({"services": {"access-token": {"owner": secret}}}))
    with pytest.raises(ReleaseError, match="catalog"):
        package(root, environment={"API_KEY": secret})
    (root / CATALOG).write_text(json.dumps({"services": {"access-token": {"owner": "iam"}}}))
    assert (package(root) / CATALOG).read_bytes() == (root / CATALOG).read_bytes()


def test_drift_aborts_before_installing_dependencies_or_pausing(tmp_path, monkeypatch):
    root = checkout(tmp_path)
    path = package(root)
    manifest = validate_release(path)
    (root / CATALOG).write_text('{"services":{"different":{}}}')
    driver = ReleaseDriver(
        root, tmp_path / "state", python=sys.executable, config_root=root, data_root=root
    )
    monkeypatch.setattr(driver, "_env", lambda: {})
    monkeypatch.setattr(driver, "_run", lambda *_a, **_k: pytest.fail("started build"))
    with pytest.raises(CatalogError, match="differs"):
        driver.prepare(path, manifest)
    with pytest.raises(CatalogError, match="Repackage"):
        check_active_catalog({"files": {"Dockerfile.worker": "test"}}, root, {})


def test_candidate_image_is_checked_offline_and_before_switch(tmp_path, monkeypatch):
    root = checkout(tmp_path)
    path = package(root)
    manifest = validate_release(path)
    driver = ReleaseDriver(
        root, tmp_path / "state", python=sys.executable, config_root=root, data_root=root
    )
    commands = []
    image = "sha256:" + "c" * 64

    def run(command, **kwargs):
        commands.append(command)
        if command[1:3] == ["image", "inspect"]:
            return image
        if command[1] == "run":
            assert "--read-only" in command and "--rm" in command
            assert command[command.index("--network") + 1] == "none"
            assert "--mount" not in command and image in command
            return manifest["files"][CATALOG]
        return ""

    monkeypatch.setattr(driver, "_env", lambda: {})
    monkeypatch.setattr(driver, "_run", run)
    assert driver.prepare(path, manifest)["worker_image"] == image
    assert commands[-1][1] == "run"
    with pytest.raises(CatalogError, match="does not contain"):
        check_image_catalog(lambda *_a, **_k: "0" * 64, image, manifest["files"][CATALOG])


def test_unversioned_compose_checks_the_actual_config_and_never_edits_it(tmp_path):
    root = checkout(tmp_path)
    external = tmp_path / "current.json"
    original = (root / CATALOG).read_bytes()
    external.write_bytes(original)
    env = {"ONCALL_CONFIG_ROOT": str(tmp_path), "SERVICE_CATALOG_PATH": "current.json"}
    check_workspace_catalog(root, env)
    external.write_bytes(b'{"services":{"other":{}}}')
    with pytest.raises(CatalogError, match="differs"):
        check_workspace_catalog(root, env)
    assert (root / CATALOG).read_bytes() == original
    assert json.loads(external.read_bytes()) == {"services": {"other": {}}}


class CatalogDriver(ReleaseDriver):
    """Exercise real package selection and native env, simulating only Docker and services."""

    def __init__(self, root, state):
        super().__init__(root, state, python=sys.executable, config_root=root, data_root=root)
        self.native = [
            ServiceSpec(name, ["host-python"], root, env={"ONCALL_CONFIG_ROOT": str(root)})
            for name in ("api", "monitor", "cls")
        ]
        self.fail = None
        self.prepared = []
        self.resumed = []
        self.images = {}
        self.pauses = 0

    def schema(self):
        return "schema1"

    def _run(self, command, **kwargs):
        assert command[:2] == [self.docker, "run"]
        assert "--rm" in command and "--network" in command and "none" in command
        image = command[command.index("python") + 1]
        return self.images[image]

    def prepare(self, path, manifest):
        self.prepared.append(manifest["version"])
        digest = check_active_catalog(manifest, self.config_root, {})
        executable = path / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        executable.parent.mkdir(parents=True)
        executable.touch()
        image = "sha256:" + digest
        self.images[image] = digest
        return {"python": str(executable), "worker_image": image}

    def pause(self):
        self.pauses += 1

    def start_version(self, record):
        cli.refresh_release_services(self.native, self.state)
        locations = {s.env["SERVICE_CATALOG_PATH"] for s in self.native}
        assert locations == {str(Path(record["path"]) / CATALOG)}
        assert all(s.env["ONCALL_CONFIG_ROOT"] == str(self.root) for s in self.native)
        assert record["catalog_sha256"] == self.images[record["worker_image"]]
        self.resumed.append(set(json.loads(Path(locations.pop()).read_bytes())["services"]))

    def smoke(self, record):
        return record["version"] != self.fail

    def resume(self):
        pass

    def abort_candidate(self, previous):
        pass


def deploy_pair(tmp_path, *, fail=False):
    root = checkout(tmp_path)
    state = tmp_path / "state"
    driver = CatalogDriver(root, state)
    old = package(root)
    initial = activate_release(old, state, driver=driver, bootstrap=True)
    (root / CATALOG).write_text('{"services":{"billing":{}}}')
    new = package_release(root, old.parent, "test-v2", compatible_schemas=["schema1"])
    if fail:
        driver.fail = "test-v2"
        with pytest.raises(ReleaseError, match="rolled back"):
            activate_release(new, state, driver=driver)
    else:
        activate_release(new, state, driver=driver)
    return driver, initial


@pytest.mark.parametrize("automatic", [True, False])
def test_both_rollbacks_restore_previous_catalog_without_rebuild_or_config_mutation(
    tmp_path, automatic
):
    driver, initial = deploy_pair(tmp_path, fail=automatic)
    if not automatic:
        restored = activate_release(None, driver.state, driver=driver, rollback=True)
        assert restored["python"] == initial["python"]
        assert restored["worker_image"] == initial["worker_image"]
    assert driver.prepared == ["test-v1", "test-v2"]
    assert driver.resumed == [{"orders"}, {"billing"}, {"orders"}]
    assert set(json.loads((driver.root / CATALOG).read_bytes())["services"]) == {"billing"}
    restart = [ServiceSpec("api", ["python"], driver.root)]
    cli.refresh_release_services(restart, driver.state)
    assert restart[0].env["SERVICE_CATALOG_PATH"] == str(Path(initial["path"]) / CATALOG)


@pytest.mark.parametrize("problem", ["digest", "image", "python", "missing"])
def test_bad_rollback_fails_before_drain_and_leaves_pointer_unchanged(tmp_path, problem):
    driver, initial = deploy_pair(tmp_path)
    pointer = driver.state / "active-release.json"
    current = json.loads(pointer.read_text())
    if problem == "digest":
        current["previous"]["catalog_sha256"] = "a" * 64
    elif problem == "image":
        driver.images[initial["worker_image"]] = "a" * 64
    elif problem == "python":
        Path(initial["python"]).unlink()
    else:
        current["previous"] = None
    pointer.write_text(json.dumps(current))
    before = pointer.read_bytes()
    with pytest.raises(ReleaseError):
        activate_release(None, driver.state, driver=driver, rollback=True)
    assert pointer.read_bytes() == before
    assert driver.pauses == 2 and driver.prepared == ["test-v1", "test-v2"]
