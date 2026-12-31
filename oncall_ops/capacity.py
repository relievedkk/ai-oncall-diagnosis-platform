"""Bounded capacity drill controller. All application imports live in an isolated child."""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

VERSION = 1
MODE = "asgi_postgres"
SOURCE_MODE = "asgi_business_source"
READ_MODE = "preproduction_readonly"
DATABASE = "oncall_capacity"
ROUTES = ("firing", "duplicate", "workspace", "detail", "resolved")
LIMITATIONS = (
    "Synthetic traffic against an isolated local ASGI application and PostgreSQL schema.",
    "No proxy, network ingress, SSE, broker delivery, diagnosis completion, model or operator actions.",
    "The highest passed stage is an observed test point, not production capacity.",
)


def isolated_url(url: str, test_url: str) -> str:
    """Keep URL parsing unambiguous across the ORM and driver. No DSN query overrides."""
    if url != test_url or not re.fullmatch(
        r"postgresql\+asyncpg://[A-Za-z0-9_.-]+:(?:[A-Za-z0-9_.~!$&'()*+,=-]|%[\dA-Fa-f]{2})+"
        r"@127\.0\.0\.1:[1-9][0-9]{0,4}/oncall_capacity",
        url,
    ):
        raise ValueError(
            "需要相同的 DATABASE_URL 和 TEST_DATABASE_URL，且必须使用回环地址及专用压测库"
        )
    port = int(url.split("@")[1].split(":")[1].split("/")[0])
    if port > 65535:
        raise ValueError("压测端口无效")
    return url


@dataclass(frozen=True)
class Plan:
    rates: list[int]
    seconds: int = 10
    workers: int = 8
    warmup: int = 2
    p95_ms: int = 500
    timeout_ms: int = 3000
    max_error_pct: float = 1.0
    min_cycles: int = 10

    def __post_init__(self):
        if (
            not isinstance(self.rates, list)
            or not 1 <= len(self.rates) <= 10
            or any(type(rate) is not int or not 1 <= rate <= 200 for rate in self.rates)
            or sorted(set(self.rates)) != self.rates
        ):
            raise ValueError("速率必须递增，每秒 1 至 200 个周期，最多 10 档")
        for value, low, high in [
            (self.seconds, 1, 300),
            (self.workers, 1, 64),
            (self.warmup, 0, 30),
            (self.timeout_ms, 100, 10000),
            (self.p95_ms, 1, self.timeout_ms),
            (self.min_cycles, 1, 20000),
        ]:
            if type(value) is not int or not low <= value <= high:
                raise ValueError("时长、并发、时延、最低样本量或超时参数超出范围")
        if type(self.max_error_pct) not in (float, int) or not 0 <= self.max_error_pct <= 10:
            raise ValueError("错误率阈值必须在 0% 至 10% 之间")
        if sum(self.rates) * self.seconds + self.rates[0] * self.warmup > 20000:
            raise ValueError("包含预热在内最多允许 20000 个周期")
        if self.seconds * len(self.rates) + self.warmup > 900:
            raise ValueError("总发压时间不得超过 900 秒")


def read_settings(plan: Plan, host: str) -> dict:
    """An explicitly named test gateway must opt in before receiving a bearer token."""
    origin = os.getenv("ONCALL_CAPACITY_READ_ORIGIN", "")
    marker = os.getenv("ONCALL_CAPACITY_READ_MARKER", "")
    token = os.getenv("ONCALL_CAPACITY_READ_TOKEN", "")
    if (
        plan.rates[-1] > 5
        or plan.workers > 4
        or plan.warmup + plan.seconds * len(plan.rates) > 120
        or plan.timeout_ms > 5000
    ):
        raise ValueError("预生产只读演练上限为每秒 5 轮、并发 4、总发压 120 秒、超时 5000 毫秒")
    if (
        len(host) > 253
        or origin != "https://" + host
        or not re.fullmatch(
            r"(?:staging|preprod)\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host
        )
    ):
        raise ValueError("仅允许明确确认的 staging 或 preprod HTTPS 预生产网关")
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", marker)
        or not re.fullmatch(r"[A-Za-z0-9._~-]{32,512}", token)
        or token
        in (
            marker,
            os.getenv("API_KEY"),
            os.getenv("ALERTMANAGER_WEBHOOK_TOKEN"),
            os.getenv("DASHSCOPE_API_KEY"),
        )
    ):
        raise ValueError("请分别提供预生产演练标识和专属只读令牌，不可复用现有凭据")
    return {
        "ONCALL_CAPACITY_READ_ORIGIN": origin,
        "ONCALL_CAPACITY_READ_MARKER": marker,
        "ONCALL_CAPACITY_READ_TOKEN": token,
    }


def report_for(plan: Plan, mode: str = MODE) -> dict:
    return {
        "schema_version": VERSION,
        "mode": mode,
        "run_id": uuid4().hex,
        "created_at": datetime.now(UTC).isoformat(),
        "plan": asdict(plan),
        "environment": {
            "python": platform.python_version(),
            "system": platform.system(),
            "cpu_count": os.cpu_count(),
        },
        "passed": False,
        "stop_reason": None,
        "highest_passed_rate": None,
        "cleanup_verified": False,
        "warmup": None,
        "stages": [],
        "comparison": None,
        "limitations": list(LIMITATIONS)
        if mode in (MODE, SOURCE_MODE)
        else [
            "Preproduction read-only gateway. One cycle is a workspace query and a job-list query.",
            "No alert delivery, diagnosis execution, model, SSE, or database mutation was exercised.",
        ],
    }


def statistics(samples: list[tuple[str, float, str]]) -> dict:
    times = sorted(duration for _, duration, _ in samples)
    count = len(times)
    errors = sum(outcome != "ok" for _, _, outcome in samples)

    def percentile(fraction):
        return round(times[math.ceil(count * fraction) - 1], 3) if count else None

    return {
        "requests": count,
        "successes": count - errors,
        "errors": errors,
        "limited": sum(code == "http_429" for _, _, code in samples),
        "timeouts": sum(code == "timeout" for _, _, code in samples),
        "error_pct": round(100 * errors / count, 4) if count else None,
        "p50_ms": percentile(0.5),
        "p95_ms": percentile(0.95),
        "p99_ms": percentile(0.99),
    }


def evaluate_stage(stage: dict, plan: Plan, *, warmup: bool = False) -> list[str]:
    reasons = []
    if stage["started"] != stage["planned"] or stage["dropped"]:
        reasons.append("load_not_sustained")
    if stage["completed"] < (1 if warmup else plan.min_cycles):
        reasons.append("insufficient_cycles")
    if not stage["audit"]["valid"]:
        reasons.append("audit_mismatch")
    if stage["requests"] == 0 or stage["errors"] * 100 > plan.max_error_pct * stage["requests"]:
        reasons.append("error_budget")
    if not warmup and any(
        item["p95_ms"] is None or item["p95_ms"] > plan.p95_ms for item in stage["routes"].values()
    ):
        reasons.append("route_p95")
    if stage["aborted"]:
        reasons.append("safety_stop")
    return reasons


def _complete_stage(stage, plan, mode, rate, *, warmup=False):
    """Recheck denominators before displaying performance changes."""
    if not isinstance(stage, dict):
        return False
    cycles = rate * (plan.warmup if warmup else plan.seconds)
    paths = {"workspace", "jobs"} if mode == READ_MODE else set(ROUTES)
    routes = stage.get("routes")
    audit = stage.get("audit")
    if (
        stage.get("passed") is not True
        or stage.get("rate") != rate
        or any(stage.get(key) != cycles for key in ("planned", "started", "completed"))
        or stage.get("unissued") != 0
        or stage.get("dropped") != 0
        or stage.get("reasons") != []
        or stage.get("aborted") is not None
        or stage.get("failures") != []
        or not isinstance(routes, dict)
        or set(routes) != paths
        or not isinstance(audit, dict)
        or audit.get("valid") is not True
    ):
        return False
    for entry in [stage, *routes.values()]:
        requests = cycles * len(paths) if entry is stage else cycles
        if (
            not isinstance(entry, dict)
            or entry.get("requests") != requests
            or entry.get("successes") != requests
            or any(entry.get(key) != 0 for key in ("errors", "limited", "timeouts", "error_pct"))
        ):
            return False
        times = [entry.get(key) for key in ("p50_ms", "p95_ms", "p99_ms")]
        if not all(type(t) in (float, int) and 0 <= t <= 1e9 for t in times) or times != sorted(
            times
        ):
            return False
    if mode in (MODE, SOURCE_MODE):
        if audit.get("notifications") != 2 * cycles or any(
            audit.get(key) != cycles for key in ("jobs", "resolved", "pending")
        ):
            return False
    elif audit.get("read_only") is not True:
        return False
    elapsed = stage.get("elapsed_s")
    rps = stage.get("rps")
    if (
        type(elapsed) not in (int, float)
        or not 0 < elapsed <= 10000
        or type(rps) not in (int, float)
        or not 0 < rps <= 1e9
    ):
        return False
    # Stored duration is rounded to four decimals and throughput to three.
    if abs(rps * elapsed - stage["requests"]) > 0.000051 * rps + 0.00051 * elapsed:
        return False
    return not evaluate_stage(stage, plan, warmup=warmup)


def read_baseline(path: Path, plan: Plan, mode: str = MODE) -> dict:
    with path.open("rb") as handle:
        raw = handle.read(1_048_577)
    if len(raw) > 1_048_576:
        raise ValueError("基线超过 1 MiB")
    data = json.loads(raw)
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != VERSION
        or data.get("mode") != mode
        or data.get("plan") != asdict(plan)
        or data.get("passed") is not True
        or data.get("stop_reason") is not None
        or data.get("highest_passed_rate") != plan.rates[-1]
        or data.get("cleanup_verified") is not True
        or not isinstance(data.get("environment"), dict)
        or not isinstance(data.get("stages"), list)
        or len(data["stages"]) != len(plan.rates)
        or not re.fullmatch("[0-9a-f]{32}", str(data.get("run_id")))
    ):
        raise ValueError("仅能对照同版本、同计划且完整通过的基线")
    if (
        plan.warmup
        and not _complete_stage(data.get("warmup"), plan, mode, plan.rates[0], warmup=True)
    ) or (not plan.warmup and data.get("warmup") is not None):
        raise ValueError("基线预热值不完整")
    for rate, stage in zip(plan.rates, data["stages"], strict=True):
        if not _complete_stage(stage, plan, mode, rate):
            raise ValueError("基线档位数据有误")
    return data


def compare(result: dict, baseline: dict) -> dict:
    if result["mode"] != baseline["mode"]:
        return {"comparable": False, "reason": "mode_mismatch", "stages": []}
    if result["environment"] != baseline["environment"]:
        return {"comparable": False, "reason": "environment_mismatch", "stages": []}
    deltas = []
    for stage, old in zip(result["stages"], baseline["stages"], strict=False):
        deltas.append(
            {
                "rate": stage["rate"],
                **{
                    key + "_delta": round(stage[key] - old[key], 4)
                    if stage.get(key) is not None
                    else None
                    for key in ["rps", "p95_ms", "error_pct"]
                },
            }
        )
    return {"comparable": True, "baseline_id": baseline["run_id"], "stages": deltas}


def _run(plan: Plan, host: str | None = None, *, business_source: bool = False) -> dict:
    # No deployed credentials, proxy variables, service endpoints or provider settings.
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in {"SYSTEMROOT", "PATH", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL"}
    }
    env["PYTHONUTF8"] = "1"
    if host:
        command = ["--confirm-read", host]
        env.update(read_settings(plan, host))
    else:
        url = isolated_url(os.getenv("DATABASE_URL", ""), os.getenv("TEST_DATABASE_URL", ""))
        env.update(DATABASE_URL=url, TEST_DATABASE_URL=url)
        command = ["--confirm", DATABASE]
        if business_source:
            command.append("--business-source")
    timeout = 120 + plan.warmup + len(plan.rates) * (plan.seconds + 70)
    process = subprocess.run(
        [sys.executable, "-B", "-m", "app.capacity_probe", *command],
        env=env,
        input=json.dumps(asdict(plan)),
        capture_output=True,
        text=True,
        encoding="utf8",
        timeout=timeout,
        check=False,
        cwd=Path(__file__).resolve().parents[1],
    )
    # Never forward application logs, tracebacks, request bodies or connection strings.
    for line in reversed(process.stdout.splitlines()):
        if process.returncode == 0 and line.startswith("CAPACITY:"):
            return json.loads(line.removeprefix("CAPACITY:"))
    raise RuntimeError("压测进程未正常返回，请检查隔离库权限和运行环境")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="本地隔离写入与预生产只读容量演练")
    commands = parser.add_subparsers(dest="command", required=True)
    run = argparse.ArgumentParser(add_help=False)
    run.add_argument("--rates", help="每秒业务周期数，逗号分隔")
    run.add_argument("--seconds", type=int, default=10)
    run.add_argument("--workers", type=int)
    run.add_argument("--warmup", type=int, default=2)
    run.add_argument("--p95-ms", type=int, default=500)
    run.add_argument("--timeout-ms", type=int, default=3000)
    run.add_argument("--min-cycles", type=int, default=10)
    run.add_argument("--max-error-pct", type=float, default=1)
    run.add_argument("--baseline", type=Path)
    run.add_argument("--out", type=Path, required=True)
    local = commands.add_parser("run", parents=[run], help="本机隔离数据库读写演练")
    local.add_argument("--confirm", choices=[DATABASE], required=True)
    local.add_argument(
        "--business-source", action="store_true", help="使用专属预生产来源与临时令牌"
    )
    read = commands.add_parser("read", parents=[run], help="授权预生产网关只读演练")
    read.add_argument("--confirm-host", required=True)
    args = parser.parse_args(argv)
    if args.workers is None:
        args.workers = 2 if args.command == "read" else 8
    if args.rates is None:
        args.rates = "1,2" if args.command == "read" else "2,5,10"
    try:
        if not re.fullmatch(r"\d{1,3}(,\d{1,3}){0,9}", args.rates):
            raise ValueError("速率格式错误")
        plan = Plan(
            [int(v) for v in args.rates.split(",")],
            args.seconds,
            args.workers,
            args.warmup,
            args.p95_ms,
            args.timeout_ms,
            args.max_error_pct,
            args.min_cycles,
        )
        mode = (
            READ_MODE if args.command == "read" else SOURCE_MODE if args.business_source else MODE
        )
        baseline = read_baseline(args.baseline, plan, mode) if args.baseline else None
        if mode == READ_MODE:
            read_settings(plan, args.confirm_host)
        else:
            isolated_url(os.getenv("DATABASE_URL", ""), os.getenv("TEST_DATABASE_URL", ""))
        if args.out.suffix.lower() != ".json":
            raise ValueError("报告文件名必须以 .json 结尾")
        report = report_for(plan, mode)
        with args.out.open("x", encoding="utf-8") as handle:
            try:
                if mode == READ_MODE:
                    measured = _run(plan, args.confirm_host)
                elif mode == SOURCE_MODE:
                    measured = _run(plan, business_source=True)
                else:
                    measured = _run(plan)
                if not isinstance(measured, dict) or measured.get("mode") != mode:
                    raise RuntimeError("压测路径与请求不一致")
                if baseline:
                    measured["comparison"] = compare(measured, baseline)
                report = measured
            except (
                subprocess.SubprocessError,
                RuntimeError,
                OSError,
                ValueError,
                KeyboardInterrupt,
            ):
                report["stop_reason"] = "child_interrupted_verify_isolation"
            json.dump(report, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
        print(
            json.dumps(
                {
                    k: report[k]
                    for k in (
                        "run_id",
                        "passed",
                        "highest_passed_rate",
                        "stop_reason",
                        "cleanup_verified",
                    )
                }
            )
        )
        return 0 if report["passed"] else 1
    except (OSError, ValueError, RecursionError, OverflowError) as exc:
        message = (
            str(exc) if type(exc) is ValueError else "配置、基线或输出路径无效，请检查文件是否存在"
        )
        print(message, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
