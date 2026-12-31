"""Command line for a local instance drill and explicitly authorized cross-node reads."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
from contextlib import AsyncExitStack
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from oncall_ops import fleet_targets as remote
from oncall_ops.capacity import DATABASE, isolated_url
from oncall_ops.fleet_engine import (
    INGRESS,
    LAB,
    REMOTE,
    Schedule,
    base_report,
    comparison,
    failure,
    record,
    run_phase,
    valid_baseline,
)
from oncall_ops.fleet_targets import Halt, read_object


def _programs(root):
    directory = root.resolve(strict=True)
    suffix = ".exe" if os.name == "nt" else ""
    bins = {}
    for program in ("prometheus", "alertmanager", "amtool", "promtool"):
        path = (directory / (program + suffix)).resolve(strict=True)
        if path.parent != directory or not path.is_file():
            raise ValueError("监控程序目录不完整")
        bins[program] = str(path)
    return bins


def launch(mode, plan, count, programs=None):
    url = isolated_url(os.getenv("DATABASE_URL", ""), os.getenv("TEST_DATABASE_URL", ""))
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper()
        in {"SYSTEMROOT", "PATH", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL"}
    }
    env.update(DATABASE_URL=url, TEST_DATABASE_URL=url, PYTHONUTF8="1")
    settings = {
        "plan": asdict(plan) if plan else {},
        "count": count,
        "mode": mode,
        "programs": programs,
    }
    child = subprocess.run(
        [sys.executable, "-B", "-m", "app.fleet_lab", "--confirm", DATABASE],
        input=json.dumps(settings),
        text=True,
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        encoding="utf8",
        check=False,
        env=env,
        timeout=300 + (plan.total_seconds + 20 * plan.timeout if plan else 180),
    )
    for line in reversed(child.stdout.splitlines()):
        if child.returncode == 0 and line.startswith("FLEET:"):
            result = json.loads(line[6:])
            if result.get("mode") == mode and result.get("plan") == settings["plan"]:
                return result
    raise Halt("child_interrupted")


async def measure(report, plan, profile, make_client=remote.client_for):
    profile.window.check(plan.total_seconds)
    pool = {t.slot: t for t in profile.targets}
    async with AsyncExitStack() as stack:
        clients = {
            t.slot: await stack.enter_async_context(make_client(t, plan.timeout))
            for t in pool.values()
        }
        anchor = None
        for name, active, seconds in plan.phases(list(pool)):
            nodes = [pool[s] for s in active]
            anchor = await remote.handshake(clients, nodes, profile, plan.timeout, anchor)
            profile.window.check(seconds)

            async def perform(slot, peer, _, request, expected=anchor):
                async def check():
                    current = await remote.read(
                        clients[slot], pool[slot], profile, "workspace", plan.timeout
                    )
                    if current != expected:
                        raise Halt("anchor_mismatch")

                await request(slot, "workspace", check)
                await request(
                    peer,
                    "jobs",
                    lambda: remote.read(clients[peer], pool[peer], profile, "jobs", plan.timeout),
                )

            async def audit(started, completed):
                return {"valid": started == completed, "anchor_checked": completed}

            phase = await run_phase(name, active, seconds, plan, perform, audit)
            phase["anchor_nodes"] = len(nodes)
            if not record(report, phase):
                return
        # Reject an instance change even at the very end of the measurement.
        await remote.handshake(clients, list(pool.values()), profile, plan.timeout, anchor)
        report["passed"] = True


def _parse(argv):
    parser = argparse.ArgumentParser(description="跨实例容量、保留节点承载与恢复核验")
    commands = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--out", type=Path, required=True, help="新的 JSON 路径")
    load = argparse.ArgumentParser(add_help=False)
    load.add_argument("--rate", type=int, default=2, help="全局每秒周期数")
    load.add_argument("--seconds", type=int, default=10, help="正常、摘流、恢复各自的秒数")
    load.add_argument("--warmup", type=int, default=2)
    load.add_argument("--workers", type=int, default=4)
    load.add_argument("--timeout-ms", type=int, default=3000)
    load.add_argument("--p95-ms", type=int, default=500)
    load.add_argument("--min-per-node", type=int, default=10)
    load.add_argument("--withdraw", type=int, default=1, help="摘流序号，从 1 开始")
    load.add_argument("--baseline", type=Path)
    lab = commands.add_parser("lab", parents=[common, load], help="专用本地库，独立 API 进程")
    lab.add_argument("--confirm", choices=[DATABASE], required=True)
    lab.add_argument("--instances", type=int, default=2)
    receiver = commands.add_parser(
        "ingress", parents=[common], help="本地真实 Prometheus 和 Alertmanager 联调"
    )
    receiver.add_argument("--confirm", choices=[DATABASE], required=True)
    receiver.add_argument("--monitoring-bin", type=Path, required=True)
    read = commands.add_parser("read", parents=[common, load], help="已授权的预生产网关，仅 GET")
    for name in ("cluster", "nodes", "pods", "targets"):
        read.add_argument("--" + name, type=Path, required=True)
    read.add_argument("--confirm-release", required=True)
    return parser.parse_args(argv)


def _prepare(args):
    mode = {"read": REMOTE, "lab": LAB, "ingress": INGRESS}[args.command]
    if args.out.suffix.lower() != ".json":
        raise ValueError("需使用 JSON 文件")
    if mode == REMOTE:
        profile = remote.from_files(args)
        topology = [{"slot": t.slot, "zone": t.zone} for t in profile.targets]
    else:
        isolated_url(os.getenv("DATABASE_URL", ""), os.getenv("TEST_DATABASE_URL", ""))
        profile = None
        count = args.instances if mode == LAB else 2
        if not 2 <= count <= 4:
            raise ValueError("本机至少 2 个、最多 4 个实例")
        topology = [{"slot": f"api-{i + 1:02}", "zone": "local"} for i in range(count)]
    plan = base = programs = None
    if mode == INGRESS:
        programs = _programs(args.monitoring_bin)
    else:
        plan = Schedule(
            args.rate,
            args.seconds,
            args.warmup,
            args.workers,
            args.timeout_ms,
            args.p95_ms,
            args.min_per_node,
            args.withdraw,
        )
        plan.validate(mode, len(topology))
        if args.baseline:
            base = read_object(args.baseline, 1024 * 1024)
            if not valid_baseline(base, mode, plan, topology):
                raise ValueError("基线必须是同一范围、拓扑和计划的通过报告")
    return mode, plan, topology, profile, programs, base


def main(argv=None):
    args = _parse(argv)
    try:
        mode, plan, topology, profile, programs, base = _prepare(args)
        with args.out.open("x", encoding="utf8") as out:
            report = base_report(mode, plan, topology)
            try:
                if mode == REMOTE:
                    report["environment"] = profile.environment()
                    asyncio.run(measure(report, plan, profile))
                else:
                    report = launch(mode, plan, len(topology), programs)
                if base:
                    report["comparison"] = comparison(base, report)
            except (Exception, KeyboardInterrupt) as exc:
                report["passed"] = False
                report["stop_reason"] = failure(exc)
            report["finished_at"] = datetime.now(UTC).isoformat()
            if plan and report["passed"] and not valid_baseline(report, mode, plan, topology):
                report["passed"] = False
                report["stop_reason"] = "inconsistent_measurements"
            json.dump(report, out, ensure_ascii=False, allow_nan=False, indent=2)
            out.write("\n")
    except (
        ValueError,
        TypeError,
        OSError,
        KeyError,
        IndexError,
        AttributeError,
        RecursionError,
        OverflowError,
    ):
        print(
            "无法运行，请检查参数、隔离库、目标版本与身份、网关授权、基线或输出路径。",
            file=sys.stderr,
        )
        return 2
    print(
        json.dumps(
            {
                key: report[key]
                for key in ("mode", "run_id", "passed", "stop_reason", "cleanup_verified")
            }
        )
    )
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
