"""An unshared Docker folder must not silently discard Worker log events."""

import csv
from pathlib import PureWindowsPath
from types import SimpleNamespace

import pytest

from oncall_ops import cli, compose_start, docker, release_driver
from oncall_ops.releases import ReleaseError
from oncall_ops.spool_mount import (
    DEFAULT_IMAGE,
    SPOOL_PATH,
    mount_candidates,
    spool_enabled,
    verified_spool_mount,
)


def test_current_drive_precedes_an_obsolete_configured_path():
    folder = PureWindowsPath(r"D:\new folder\日志\cls-events")
    stale = "/run/desktop/mnt/d/old/logs/cls-events"
    assert mount_candidates(folder, stale) == [
        "/run/desktop/mnt/d/new folder/日志/cls-events",
        str(folder),
        stale,
    ]
    assert len(mount_candidates(folder, str(folder))) == 2
    assert not spool_enabled({"CLS_LOG_SPOOL_ENABLED": "false"})
    assert spool_enabled({"CLS_LOG_SPOOL_ENABLED": "TRUE"})


def test_non_root_probe_retries_and_requires_a_visible_reply(tmp_path):
    data = tmp_path / "here, with spaces"
    folder = data / "logs" / "cls-events"
    attempts = []

    def run(command, timeout):
        assert command[:7] == ["run", "--rm", "--pull", "never", "--network", "none", "--read-only"]
        assert "--cap-drop" in command and "ALL" in command and "no-new-privileges" in command
        assert timeout < 60 and "10001" in command[-4]
        source = next(csv.reader([command[command.index("--mount") + 1]]))[1]
        attempts.append(source)
        marker, reply = (folder / name for name in command[-2:])
        assert marker.is_file() and marker.name not in command[-4]
        assert not reply.exists()
        if len(attempts) == 1:
            raise docker.DockerUnavailable("incorrect mapping")
        reply.write_bytes(marker.read_bytes())

    path = verified_spool_mount(data, DEFAULT_IMAGE, run, configured="/alternative")
    assert attempts[-1] == "source=" + path
    assert any("here, with spaces" in candidate for candidate in attempts)
    assert len(attempts) == 2 and not list(folder.iterdir())


@pytest.mark.parametrize("mode", ["missing", "mismatch", "failure", "oversized"])
def test_wrong_mount_or_invalid_reply_does_not_start_the_application(tmp_path, mode):
    folder = tmp_path / "logs" / "cls-events"
    folder.mkdir(parents=True)
    existing = folder / "existing.jsonl"
    existing.write_bytes(b"original")

    def run(command, **kwargs):
        if mode == "missing":
            return
        if mode == "failure":
            raise RuntimeError("sensitive docker stderr")
        marker, reply = (folder / name for name in command[-2:])
        reply.write_bytes(marker.read_bytes() + b"X" if mode == "oversized" else b"other")

    with pytest.raises(RuntimeError, match="UID 10001") as exc:
        verified_spool_mount(tmp_path, DEFAULT_IMAGE, run)
    assert "sensitive docker" not in str(exc.value)
    assert list(folder.iterdir()) == [existing] and existing.read_bytes() == b"original"


def test_refuses_option_in_place_of_image(tmp_path):
    with pytest.raises(ValueError):
        verified_spool_mount(
            tmp_path, "--privileged", lambda *a, **kw: pytest.fail("ran a command")
        )


def test_managed_start_uses_verified_mount_before_any_up(tmp_path, monkeypatch):
    calls = []
    verified = "/run/desktop/mnt/d/new/logs/cls-events"

    class Engine:
        def __init__(self, *args, environment, **kwargs):
            self.environment = dict(environment)

        def run(self, args, **kwargs):
            calls.append(args)
            if "up" in args:
                assert self.environment[SPOOL_PATH] == verified

    def mount(data, image, run, *, configured):
        assert data == tmp_path and image == DEFAULT_IMAGE and configured == "/old"
        assert sum("build" in cmd for cmd in calls) == 1
        assert not any("up" in cmd for cmd in calls)
        return verified

    monkeypatch.setattr(docker, "DockerRunner", Engine)
    monkeypatch.setattr(compose_start, "verified_spool_mount", mount)
    monkeypatch.setattr(cli, "validate_managed_credentials", lambda env: None)
    monkeypatch.setattr(cli, "_supervise", lambda *args: 0)
    env = {"AUTH_ENABLED": "true", "CLS_LOG_SPOOL_ENABLED": "true", SPOOL_PATH: "/old"}
    args = SimpleNamespace(foreground=True, python=__file__, docker="docker")
    assert cli._start(args, tmp_path, tmp_path, tmp_path, tmp_path / "state", env) == 0
    assert env[SPOOL_PATH] == verified and any("up" in cmd for cmd in calls)


def test_release_probe_failure_never_launches_the_candidate(tmp_path, monkeypatch):
    calls = []
    driver = release_driver.ReleaseDriver(
        tmp_path,
        tmp_path / "state",
        python="python",
        config_root=tmp_path,
        data_root=tmp_path,
    )
    driver._candidate_guard = {}
    monkeypatch.setattr(driver, "_env", lambda: {"CLS_LOG_SPOOL_ENABLED": "true"})
    monkeypatch.setattr(driver, "_run", lambda args, **kwargs: calls.append(args))
    with pytest.raises(ReleaseError, match="shared log directory"):
        driver.start_version({"worker_image": "sha256:" + "a" * 64})
    assert calls and all(cmd[1] == "run" for cmd in calls)
    assert not list((tmp_path / "logs" / "cls-events").iterdir())


@pytest.mark.parametrize("mode", ["verified", "failed", "disabled"])
def test_quick_start_respects_host_data_and_never_rewrites_config(
    tmp_path, monkeypatch, capsys, mode
):
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "moved workspace"
    for key in ("ONCALL_DATA_ROOT", "CLS_LOG_SPOOL_ENABLED", "ONCALL_WORKER_IMAGE", SPOOL_PATH):
        monkeypatch.delenv(key, raising=False)
    env = tmp_path / ".env"
    config = (
        "API_KEY=private-configuration\n"
        f"ONCALL_DATA_ROOT='{data}'\n"
        f"CLS_LOG_SPOOL_ENABLED={'true' if mode != 'disabled' else 'false'}\n"
        "ONCALL_WORKER_IMAGE=worker:dev\n"
        "CLS_LOG_SPOOL_DOCKER_PATH=/old\n"
    )
    env.write_text(config, encoding="utf-8")
    verified = "/run/desktop/mnt/d/new/logs/cls-events"
    calls = []

    class Engine:
        def __init__(self, *, environment, env_file):
            assert env_file == env
            assert "API_KEY" not in environment
            self.environment = dict(environment)

        def run(self, command, *, cwd, timeout):
            assert cwd == tmp_path and timeout == 1800
            calls.append(command)
            if "up" in command:
                expected = str(data / "logs" / "cls-events") if mode == "disabled" else verified
                assert self.environment[SPOOL_PATH] == expected
                assert "--remove-orphans" in command
                assert ("--build" if mode == "disabled" else "--no-build") in command

    def mount(folder, image, run, *, configured):
        assert folder == data and image == "worker:dev" and configured == "/old"
        assert len(calls) == 1 and calls[0][-1] == "build"
        if mode == "failed":
            raise RuntimeError("private-configuration")
        return verified

    monkeypatch.setattr(compose_start, "DockerRunner", Engine)
    monkeypatch.setattr(compose_start, "verified_spool_mount", mount)
    assert compose_start.main() == int(mode == "failed")
    assert sum("up" in c for c in calls) == int(mode != "failed")
    assert len(calls) == (2 if mode == "verified" else 1)
    assert env.read_text(encoding="utf-8") == config
    output = capsys.readouterr()
    assert "private-configuration" not in output.out + output.err
    assert ("cls-events" in output.err) == (mode == "failed")


def test_pinned_restart_checks_the_release_image_and_does_not_build(tmp_path, monkeypatch):
    image = "sha256:" + "7" * 64
    env = {"ONCALL_WORKER_IMAGE": image, "CLS_LOG_SPOOL_ENABLED": "1"}
    calls = []
    engine = SimpleNamespace(
        environment=dict(env), run=lambda command, **kwargs: calls.append(command)
    )

    def mount(folder, candidate, run, *, configured):
        assert not calls and candidate == image and configured == ""
        return "/verified"

    monkeypatch.setattr(compose_start, "verified_spool_mount", mount)
    compose_start.start_project_services(engine, tmp_path, tmp_path, env, pinned=True)
    assert len(calls) == 2 and all("--no-build" in c and "up" in c for c in calls)
    assert all("--remove-orphans" not in c and "diagnosis-migrate" not in c for c in calls)
    assert "--wait" in calls[0] and "--no-deps" in calls[1]
    assert engine.environment[SPOOL_PATH] == "/verified"
