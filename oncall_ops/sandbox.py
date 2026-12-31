"""Disposable local Linux containers. No ports published, no kubeconfig, no host mounts."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from oncall_ops import sandbox_plan as plan
from oncall_ops.fleet_engine import CONTAINERS, base_report, valid_baseline
from oncall_ops.fleet_targets import Halt

ROOT = Path(__file__).resolve().parents[1]
LAB = ROOT / "tests" / "sandbox"
PRUNE = (
    "langchain-milvus",
    "pymilvus",
    "fastmcp",
    "langchain-community",
    "langchain-mcp-adapters",
    "dashscope",
    "pypdf",
    "docx2txt",
    "langchain-text-splitters",
)
TOPOLOGY = [{"slot": f"api-0{i}", "zone": "local"} for i in (1, 2)]


def local_endpoint(endpoint):
    return (
        endpoint.lower()
        in {"npipe:////./pipe/dockerdesktoplinuxengine", "npipe:////./pipe/docker_engine"}
        or endpoint in ("unix:///var/run/docker.sock", "unix:///run/docker.sock")
        or endpoint == f"unix://{(Path.home() / '.docker/run/docker.sock').as_posix()}"
    )


def prepare(temp: Path):
    target = temp / "build"
    target.mkdir()
    manifest = temp / "manifest"
    manifest.mkdir()
    for filename in ("pyproject.toml", "uv.lock"):
        shutil.copyfile(ROOT / filename, manifest / filename)
    cmd = ["uv", "export", "--no-dev", "--frozen", "--no-emit-project"]
    for item in PRUNE:
        cmd.extend(["--prune", item])
    cmd.extend(["--output-file", "../linux5.txt", "--offline", "--quiet"])
    run(cmd, manifest, 45)
    shutil.copyfile(temp / "linux5.txt", target / "requirements.txt")
    # Only source and schema code crosses the build boundary.
    for module in ("app", "oncall_logging", "oncall_ops", "migrations"):
        for src in (ROOT / module).rglob("*.py"):
            if src.is_symlink() or not src.resolve().is_relative_to(ROOT / module):
                raise Halt("unexpected_source")
            out = target / src.relative_to(ROOT)
            out.parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(src, out)
    shutil.copyfile(ROOT / "alembic.ini", target / "alembic.ini")
    shutil.copyfile(LAB / "runtime.py", target / "sandbox_runtime.py")
    shutil.copyfile(LAB / "Dockerfile", target / "Dockerfile")
    if (target / "Dockerfile").read_text(encoding="utf8").splitlines()[0] != "FROM " + plan.BASE:
        raise Halt("base_mismatch")
    return target


def run(cmd, cwd, timeout, *, stdin=None):
    # No command shell, deployment variables, compose overrides or inherited env files.
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "PATH",
            "HOME",
            "USERPROFILE",
            "LOCALAPPDATA",
            "APPDATA",
            "WINDIR",
            "SYSTEMROOT",
            "TEMP",
            "TMP",
            "TMPDIR",
            "LANG",
            "LANGUAGE",
            "LC_ALL",
            "PROGRAMDATA",
            "PATHEXT",
        }
    }
    env.update(COMPOSE_DISABLE_ENV_FILE="1", DOCKER_CLI_HINTS="false")
    result = subprocess.run(
        cmd,
        input=stdin,
        cwd=cwd,
        env=env,
        capture_output=True,
        timeout=timeout,
        check=False,
        text=True,
        encoding="utf8",
        errors="replace",
    )
    if result.returncode:
        raise Halt("command_failed")
    return result.stdout.strip()


class Lab:
    def __init__(self, context, temp):
        self.temp = temp
        self.context = context
        self.prefix = ["docker", "--context", context]
        self.project = "oclab" + uuid4().hex
        self.tag = self.project + ":test"
        self.spec = None
        self.built = False

    def cli(self, *cmd, timeout=35):
        return run([*self.prefix, *cmd], self.temp, timeout)

    def verify(self):
        if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,60}", self.context):
            raise Halt("context")
        endpoint = self.cli(
            "context", "inspect", self.context, "--format", "{{.Endpoints.docker.Host}}"
        )
        if not local_endpoint(endpoint):
            raise Halt("local_only")
        if self.cli("version", "--format", "{{.Server.Os}}") != "linux":
            raise Halt("linux_only")
        self.cli("compose", "version")
        self.empty()

    def empty(self):
        for resource in ("container", "volume", "network"):
            args = ["-a"] if resource == "container" else []
            ids = self.cli(
                resource,
                "ls",
                *args,
                "-q",
                "--filter",
                "label=com.docker.compose.project=" + self.project,
            )
            if ids:
                raise Halt("project_not_empty")

    def compose(self, *cmd, timeout=180):
        if self.spec is None:
            raise Halt("missing_plan")
        return run(
            [*self.prefix, "compose", "--project-name", self.project, "--file", "-", *cmd],
            self.temp,
            timeout,
            stdin=json.dumps(self.spec),
        )

    def start(self, report):
        report["step"] = "preflight"
        self.verify()
        report["step"] = "images"
        for name in (plan.BASE, plan.POSTGRES, plan.BROKER, plan.MONITOR, plan.ALERTS):
            try:
                self.cli("image", "inspect", "--format", "{{.Id}}", name)
            except Halt:
                self.cli("image", "pull", name, timeout=900)
        report["step"] = "build"
        source = prepare(self.temp)
        self.cli("build", "--tag", self.tag, str(source), timeout=1800)
        self.built = True
        self.spec = plan.build(self.temp, self.tag)
        report["step"] = "dependencies"
        self.compose("up", "--detach", "--wait", "--wait-timeout", "145", "postgres", "rabbitmq")
        report["step"] = "migrations"
        self.compose("run", "--rm", "--no-deps", "-T", "init")
        report["step"] = "services"
        self.compose(
            "up",
            "--detach",
            "--no-build",
            "checkout",
            "api1",
            "api2",
            "publisher",
            "consumer",
            "prometheus",
            "alertmanager",
        )
        spaces = set()
        addresses = set()
        for name in ("api1", "api2"):
            ident = self.compose("ps", "-q", name)
            if not re.fullmatch("[0-9a-f]{12,64}", ident):
                raise Halt("missing_container")
            config = json.loads(self.cli("inspect", "--format", "{{json .NetworkSettings}}", ident))
            nets = config["Networks"]
            if list(nets) != [self.project + "_lab"] or any((config.get("Ports") or {}).values()):
                raise Halt("unexpected_network")
            spaces.add(config["SandboxID"])
            addresses.add(nets[self.project + "_lab"]["IPAddress"])
        internal = self.cli(
            "network", "inspect", "--format", "{{.Internal}}", self.project + "_lab"
        )
        if (
            internal != "true"
            or not all(spaces)
            or not all(addresses)
            or len(spaces) != 2
            or len(addresses) != 2
        ):
            raise Halt("network_isolation")
        report["step"] = "cycle"
        result = self.compose("run", "--rm", "--no-deps", "-T", "driver", timeout=390)
        # The driver's failure codes are constants. Never persist arbitrary tool output.
        for line in reversed(result.splitlines()):
            if line.startswith("OC-LAB:"):
                d = json.loads(line[7:])
                if d["mode"] != CONTAINERS or d["topology"] != TOPOLOGY:
                    raise Halt("result_scope")
                report.update(
                    {k: d[k] for k in ("phases", "cycle", "step", "passed", "stop_reason")}
                )
                report["environment"].update(
                    network_namespaces=2,
                    internal_network=True,
                    tls_verified=d["tls_verified"],
                    release=plan.RELEASE,
                    model="metric_fixture",
                )
                return
        raise Halt("missing_result")

    def close(self):
        if self.spec is not None:
            self.compose("down", "--timeout", "12", "--volumes", timeout=110)
            self.empty()
        if self.built:
            self.cli("image", "rm", self.tag)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="本机 Docker 隔离验收。需 uv、Compose、Linux 容器及首次构建所需网络。"
    )
    parser.add_argument("--context", required=True)
    parser.add_argument("--confirm", required=True, choices=["oncall-local"])
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.out.suffix.lower() != ".json":
        return 2
    try:
        with (
            args.out.open("x", encoding="utf8") as out,
            tempfile.TemporaryDirectory(prefix="oclab-") as folder,
        ):
            lab = Lab(args.context, Path(folder))
            report = base_report(CONTAINERS, plan.SCHEDULE, TOPOLOGY)
            report.update(step="init", cycle={}, project=lab.project)
            try:
                lab.start(report)
            except (Exception, KeyboardInterrupt) as exc:
                report.update(
                    passed=False,
                    stop_reason=str(exc) if isinstance(exc, Halt) else "lab_interrupted",
                )
            finally:
                try:
                    lab.close()
                    report["cleanup_verified"] = True
                except (Exception, KeyboardInterrupt):
                    report.update(passed=False, stop_reason="cleanup")
            report["finished_at"] = datetime.now(UTC).isoformat()
            if report["passed"] and not valid_baseline(report, CONTAINERS, plan.SCHEDULE, TOPOLOGY):
                report.update(passed=False, stop_reason="inconsistent_measurements")
            json.dump(report, out, ensure_ascii=False, allow_nan=False, indent=2)
            out.write("\n")
    except OSError:
        print("请检查临时目录和新建报告路径", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {k: report[k] for k in ("project", "step", "passed", "stop_reason", "cleanup_verified")}
        )
    )
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
