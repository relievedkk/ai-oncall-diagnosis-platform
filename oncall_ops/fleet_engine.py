"""Bounded open-loop multi-instance scheduling and reproducible per-node verdicts."""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import uuid4

import httpx

from app.capacity_probe import ProbeError
from oncall_ops.capacity import statistics
from oncall_ops.fleet_targets import READ_ROUTES, Halt

LAB_ROUTES = ("firing", "duplicate", "workspace", "detail", "resolved", "verify")
LAB = "loopback_processes"
REMOTE = "staging_nodes"
INGRESS = "loopback_ingress"
CONTAINERS = "isolated_containers"


@dataclass(frozen=True)
class Schedule:
    rate: int
    seconds: int
    warmup: int
    workers: int
    timeout_ms: int
    p95_ms: int
    minimum: int
    withdraw: int

    def validate(self, mode, n):
        remote = mode in (REMOTE, CONTAINERS)
        bounds = [
            (self.rate, 1, 5 if remote else 100),
            (self.seconds, 2, 40 if remote else 180),
            (self.warmup, 0, 15),
            (self.workers, 1, 4 if remote else 32),
            (self.timeout_ms, 100, 5000 if remote else 10000),
            (self.p95_ms, 1, self.timeout_ms),
            (self.minimum, 5, 5000),
            (self.withdraw, 1, n),
        ]
        if (
            mode not in {LAB, REMOTE, CONTAINERS}
            or type(n) is not int
            or not 2 <= n <= (8 if remote else 4)
            or any(type(value) is not int or not lo <= value <= hi for value, lo, hi in bounds)
            or self.rate * self.seconds // n < self.minimum
            or self.total_seconds > (120 if remote else 555)
            or self.rate * self.total_seconds > 10000
        ):
            raise ValueError("负载计划超出限制，或单个实例的周期样本不足")

    @property
    def total_seconds(self):
        return self.warmup + 3 * self.seconds

    @property
    def timeout(self):
        return self.timeout_ms / 1000

    def phases(self, slots):
        withdrawn = [slot for i, slot in enumerate(slots, 1) if i != self.withdraw]
        if self.warmup:
            yield "warmup", slots, self.warmup
        yield "steady", slots, self.seconds
        yield "withdrawn", withdrawn, self.seconds
        yield "recovered", slots, self.seconds


def base_report(mode, plan, topology):
    return {
        "schema": "oncall.fleet.report.v1",
        "mode": mode,
        "run_id": uuid4().hex,
        "created_at": datetime.now(UTC).isoformat(),
        "plan": asdict(plan) if plan else {},
        "topology": topology,
        "environment": {},
        "phases": [],
        "passed": False,
        "stop_reason": None,
        "cleanup_verified": None if mode == REMOTE else False,
        "comparison": None,
    }


def failure(exc):
    if isinstance(exc, Halt | ProbeError):
        return str(exc)
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.HTTPError):
        return "transport_error"
    if isinstance(exc, KeyError | IndexError | ValueError | TypeError | RecursionError):
        return "invalid_response"
    return "runtime_failure"


def _metrics(samples, elapsed):
    values = statistics([(r, ms, status) for _, r, ms, status in samples])
    values["rps"] = round(len(samples) / max(elapsed, 0.00001), 3)
    values["routes"] = {
        route: statistics([(r, ms, status) for _, r, ms, status in samples if r == route])
        for route in sorted({s[1] for s in samples})
    }
    return values


def reasons(phase, plan):
    errors = []
    warm = phase["name"] == "warmup"
    if phase["planned"] != phase["completed"] or phase["started"] != phase["completed"]:
        errors.append("load_not_sustained")
    if phase["errors"] or phase["aborted"]:
        errors.append("request_failed")
    if not phase["audit"]["valid"]:
        errors.append("audit_mismatch")
    for node in phase["nodes"]:
        if not warm:
            if node["completed"] < plan.minimum:
                errors.append(node["slot"] + ":sample")
            if any(
                r["p95_ms"] is not None and r["p95_ms"] > plan.p95_ms
                for r in node["routes"].values()
            ):
                errors.append(node["slot"] + ":p95")
    return errors


async def run_phase(name, active, seconds, plan, perform, audit):
    """perform(slot, peer, index, request) addresses only already verified clients."""
    samples = []
    started = Counter()
    completed = Counter()
    inflight = set()
    pending = {}
    cycle_times = []
    first_drop = None
    maximum = 0
    slow = busy = 0
    delayed = 0.0
    stopped = None
    failed_at = None
    clock = time.perf_counter
    count = plan.rate * seconds
    begin = clock()

    async def request(slot, route, operation):
        nonlocal stopped, failed_at
        if stopped:
            # Already outstanding requests may finish. Never begin the next step of a cycle.
            raise Halt(stopped)
        before = clock()
        task = asyncio.current_task()
        pending[task] = (before, slot, route)
        code = "ok"
        try:
            async with asyncio.timeout(plan.timeout):
                return await operation()
        except Exception as exc:
            code = failure(exc)
            if not stopped:
                stopped = code
                failed_at = {"slot": slot, "route": route}
            raise Halt(code) from None
        finally:
            pending.pop(task, None)
            samples.append((slot, route, (clock() - before) * 1000, code))

    async def one(slot, peer, i):
        nonlocal stopped
        start = clock()
        try:
            await perform(slot, peer, i, request)
            completed[slot] += 1
            cycle_times.append((clock() - start) * 1000)
        except Exception as exc:
            stopped = stopped or failure(exc)

    async with asyncio.TaskGroup() as tasks:
        for index in range(count):
            target = begin + index / plan.rate
            await asyncio.sleep(max(0, target - clock()))
            if stopped:
                break
            lag = clock() - target
            delayed = max(delayed, lag)
            if lag >= 1 / plan.rate:
                slow += 1
            elif len(inflight) >= plan.workers:
                busy += 1
            else:
                slot = active[index % len(active)]
                peer = active[(index + 1) % len(active)]
                started[slot] += 1
                task = tasks.create_task(one(slot, peer, index))
                inflight.add(task)
                task.add_done_callback(inflight.discard)
                maximum = max(maximum, len(inflight))
            if first_drop is None and slow + busy:
                now = clock()
                # A sampled wait is evidence of contention, not attribution of a root cause.
                first_drop = {
                    "index": index,
                    "kind": "scheduler" if slow else "concurrency",
                    "in_flight": len(inflight),
                    "requests": [
                        {"slot": node, "route": route, "waiting_ms": round((now - start) * 1000, 3)}
                        for start, node, route in sorted(pending.values())
                    ],
                }
            if slow + busy >= max(3, math.ceil(count / 10)):
                stopped = "backpressure"
                break
        if not stopped:
            await asyncio.sleep(max(0, begin + seconds - clock()))
    elapsed = clock() - begin
    try:
        ledger = await audit(sum(started.values()), sum(completed.values()))
    except Exception:
        ledger = {"valid": False}
    cycle_times.sort()
    phase = {
        "name": name,
        "planned": count,
        "started": sum(started.values()),
        "completed": sum(completed.values()),
        "scheduler_drops": slow,
        "concurrency_drops": busy,
        "unissued": count - slow - busy - sum(started.values()),
        "elapsed_s": round(elapsed, 4),
        "max_lag_ms": round(delayed * 1000, 3),
        "peak_in_flight": maximum,
        "first_drop": first_drop,
        "cycle_p95_ms": round(cycle_times[math.ceil(0.95 * len(cycle_times)) - 1], 3)
        if cycle_times
        else None,
        "cycle_max_ms": round(cycle_times[-1], 3) if cycle_times else None,
        "aborted": stopped,
        "failure": failed_at,
        "audit": ledger,
        **_metrics(samples, elapsed),
        "nodes": [
            {
                "slot": slot,
                "started": started[slot],
                "completed": completed[slot],
                **_metrics([s for s in samples if s[0] == slot], elapsed),
            }
            for slot in active
        ],
    }
    phase["reasons"] = reasons(phase, plan)
    phase["passed"] = not phase["reasons"]
    return phase


def record(report, phase):
    report["phases"].append(phase)
    if not phase["passed"]:
        report["stop_reason"] = phase["name"] + ":" + (phase["aborted"] or phase["reasons"][0])
        return False
    return True


def _passed_measurement(item, count, routes, elapsed):
    if not count:
        return (
            not routes
            and not item["routes"]
            and item["rps"] == 0
            and all(
                item[k] == 0 for k in ("requests", "successes", "limited", "timeouts", "errors")
            )
            and all(item[k] is None for k in ("error_pct", "p50_ms", "p95_ms", "p99_ms"))
        )
    if (
        type(item["rps"]) not in (int, float)
        or not 0 < item["rps"] < 1e7
        or item["requests"] != count
        or item["successes"] != count
        or any(item[k] != 0 for k in ("limited", "timeouts", "errors", "error_pct"))
        or set(item["routes"]) != set(routes)
        or sum(r["requests"] for r in item["routes"].values()) != count
        or not math.isclose(
            item["rps"] * elapsed, count, abs_tol=elapsed * 0.0006 + item["rps"] * 0.00006
        )
    ):
        return False
    for r in [item, *item["routes"].values()]:
        times = [r[k] for k in ("p50_ms", "p95_ms", "p99_ms")]
        if (
            not all(type(v) in (int, float) and 0 <= v <= 1e7 for v in times)
            or times != sorted(times)
            or type(r["requests"]) is not int
            or r["requests"] <= 0
            or type(r["successes"]) is not int
            or r["successes"] != r["requests"]
            or any(r[k] != 0 for k in ("errors", "error_pct", "limited", "timeouts"))
        ):
            return False
    return True


def valid_container_cycle(data, topology):
    cycle = data["cycle"]
    return (
        len(topology) == 2
        and all(t["zone"] == "local" for t in topology)
        and data.get("step") == "complete"
        and data["comparison"] is None
        and data["cleanup_verified"] is True
        and data["environment"]["network_namespaces"] == 2
        and data["environment"]["internal_network"] is True
        and data["environment"]["tls_verified"] is True
        and data["environment"]["model"] == "metric_fixture"
        and data["environment"]["release"] == "docker-local-v1"
        and cycle["environment"] == "staging"
        and cycle["checkout_status"] == [200, 503, 200]
        and cycle["scrapes"] == [1, 0, 1]
        and all(type(v) is int for v in cycle["scrapes"])
        and cycle["excluded_as_exercise"] is True
        and all(
            type(cycle[key]) is int and cycle[key] == 1
            for key in ("jobs", "published", "completed", "resolved", "verified", "attempts")
        )
        and all(
            type(cycle[k]) in (int, float) and 0 <= cycle[k] <= 300000
            for k in ("failure_to_complete_ms", "recovery_ms")
        )
    )


def _valid_cycle_times(phase):
    # Original v1 files predate the additional complete-cycle timings.
    if "cycle_p95_ms" not in phase and "cycle_max_ms" not in phase:
        return True
    p95, maximum = phase.get("cycle_p95_ms"), phase.get("cycle_max_ms")
    return (
        type(p95) in (int, float)
        and type(maximum) in (int, float)
        and 0 <= p95 <= maximum <= phase["elapsed_s"] * 1000 + 0.1
    )


def valid_baseline(data, mode, plan, topology):
    """Reject incomplete, inconsistent and cross-scope files even if marked passed."""
    try:
        plan.validate(mode, len(topology))
        slots = [n["slot"] for n in topology]
        start = datetime.fromisoformat(data["created_at"])
        finish = datetime.fromisoformat(data["finished_at"])
        if (
            data["schema"] != "oncall.fleet.report.v1"
            or not re.fullmatch("[0-9a-f]{32}", data["run_id"])
            or start.tzinfo is None
            or finish.tzinfo is None
            or finish < start
            or slots != [f"api-{i + 1:02}" for i in range(len(slots))]
            or data["mode"] != mode
            or data["plan"] != asdict(plan)
            or any(type(v) is not int for v in data["plan"].values())
            or data["topology"] != topology
            or data["passed"] is not True
            or data["stop_reason"] is not None
            or (
                mode == LAB
                and (
                    data["cleanup_verified"] is not True
                    or any(t["zone"] != "local" for t in topology)
                    or data["distinct_processes"] != len(slots)
                    or data["process_stopped"] is not True
                    or data["instance_replaced"] is not True
                    or not 0 < data["restart_ms"] <= 90000
                    or not data["environment"]["migration"]
                    or not data["environment"]["postgres_major"]
                )
            )
            or (
                mode == REMOTE
                and (
                    data["cleanup_verified"] is not None
                    or len({t["zone"] for t in topology}) < 2
                    or any(not re.fullmatch("zone-[0-9]{2}", t["zone"]) for t in topology)
                    or data["environment"]["target_count"] != len(slots)
                    or not re.fullmatch("[a-z0-9-]{1,40}", data["environment"]["release"])
                    or not re.fullmatch("[0-9a-f]{64}", data["environment"]["profile_digest"])
                )
            )
            or (mode == CONTAINERS and not valid_container_cycle(data, topology))
            or len(data["phases"]) != 3 + bool(plan.warmup)
        ):
            return False
        for s, (name, active, seconds) in zip(data["phases"], plan.phases(slots), strict=True):
            count = seconds * plan.rate
            routes = LAB_ROUTES if mode == LAB else READ_ROUTES
            if (
                s["name"] != name
                or s["passed"] is not True
                or s["reasons"] != []
                or s["aborted"] is not None
                or s["failure"] is not None
                or s.get("first_drop") is not None
                or not _valid_cycle_times(s)
                or s["audit"]["valid"] is not True
                or s["anchor_nodes"] != len(active)
                or not 1 <= s["peak_in_flight"] <= plan.workers
                or not 0 <= s["max_lag_ms"] <= 1000 / plan.rate + 0.001
                or reasons(s, plan)
                or s["planned"] != count
                or any(s[k] for k in ("scheduler_drops", "concurrency_drops", "unissued"))
                or [n["slot"] for n in s["nodes"]] != active
                or not seconds - 0.01 <= s["elapsed_s"] <= seconds + 120
                or not _passed_measurement(s, count * len(routes), routes, s["elapsed_s"])
                or any(s["routes"][k]["requests"] != count for k in routes)
            ):
                return False
            if mode == LAB:
                if (
                    any(s["audit"][k] != count for k in ("jobs", "resolved", "pending"))
                    or s["audit"]["notifications"] != 2 * count
                    or s["audit"]["critical"] != (count + 4) // 5
                ):
                    return False
            elif s["audit"]["anchor_checked"] != count:
                return False
            for i, node in enumerate(s["nodes"]):
                expected = len(range(i, count, len(active)))
                # A very short warmup can legitimately miss a slot.
                if node["started"] != expected or node["completed"] != expected:
                    return False
                partner = len(range((i - 1) % len(active), count, len(active)))
                total = 3 * (expected + partner) if mode == LAB else expected + partner
                expected_routes = {
                    k: expected if k in ("firing", "workspace", "resolved") else partner
                    for k in routes
                }
                if not _passed_measurement(
                    node, total, {k for k, v in expected_routes.items() if v}, s["elapsed_s"]
                ):
                    return False
                for route, requests in expected_routes.items():
                    if node["routes"].get(route, {}).get("requests", 0) != requests:
                        return False
        return True
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
        return False


def comparison(base, report):
    if report["environment"] != base["environment"]:
        return {"comparable": False, "reason": "environment_mismatch"}
    return {
        "comparable": True,
        "baseline_id": base["run_id"],
        "phases": [
            {
                "name": s["name"],
                "rps_delta": round(s["rps"] - p["rps"], 3),
                "p95_ms_delta": round(s["p95_ms"] - p["p95_ms"], 3)
                if s["p95_ms"] is not None
                else None,
                "completed_delta": s["completed"] - p["completed"],
            }
            for s, p in zip(report["phases"], base["phases"], strict=False)
        ],
    }
