"""Download once, replay offline, compare a sanitized report with a frozen snapshot."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx

from app.evaluation.signal_metrics import log_report, metric_report
from app.evaluation.signal_replay import replay_history
from app.evaluation.signal_sources import (
    DEFAULT_CACHE,
    MANIFEST,
    fetch,
    load_inputs,
    packed,
    read_small,
    sha,
    write_atomic,
)


async def evaluate(cache: Path, *, frozen: bool = False) -> dict:
    data, history = load_inputs(cache, frozen=frozen)
    metrics = metric_report(data)
    logs = log_report(data["BGL_2k.log"])
    events = await replay_history(history)
    manifest = json.loads(MANIFEST.read_bytes())
    report = {
        "schema": "public-signals-v1",
        "scope": "public",
        "production_eligible": False,
        "source": {
            "nab_revision": manifest["nab_revision"],
            "loghub_revision": manifest["loghub_revision"],
            "manifest_sha256": sha(packed(manifest)),
            "incident_sha256": history["source_sha256"],
            "projection_sha256": sha(packed(history)),
        },
        "passed": all(domain["passed"] for domain in (metrics, logs, events)),
        "metrics": metrics,
        "logs": logs,
        "events": events,
    }
    report["digest"] = sha(packed(report))
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="command")
    download = commands.add_parser("fetch", help="Fetch licensed public data for offline research.")
    download.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    history = download.add_mutually_exclusive_group()
    history.add_argument(
        "--refresh-history", action="store_true", help="Update rolling Google history."
    )
    history.add_argument(
        "--frozen-history", action="store_true", help="Skip the rolling feed for an exact replay."
    )
    run = commands.add_parser(
        "run", help="Run offline, without calls to production services or models."
    )
    run.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    run.add_argument(
        "--frozen-history",
        action="store_true",
        help="Use the committed, minimized incident projection.",
    )
    target = run.add_mutually_exclusive_group()
    target.add_argument(
        "--verify", type=Path, help="Compare with a saved report. Never overwrite it."
    )
    target.add_argument(
        "--report", type=Path, help="Export aggregate JSON. Defaults to the cache directory."
    )
    args = parser.parse_args(argv)
    try:
        if args.command == "fetch":
            fetch(args.cache, refresh_history=args.refresh_history, frozen=args.frozen_history)
            print("Public data verified. See Loghub-LICENSE.txt and NAB-LICENSE.txt before use.")
            return 0
        report = asyncio.run(evaluate(args.cache, frozen=args.frozen_history))
        if args.verify:
            reference = json.loads(read_small(args.verify, 2 * 1024 * 1024))
            if packed(reference) != packed(report):
                print("Report differs. Check source digests and replay results.", file=sys.stderr)
                return 1
        else:
            path = args.report or args.cache / "report.json"
            if path.suffix.lower() != ".json":
                raise ValueError("report must be a JSON file")
            if path.exists():
                previous = json.loads(read_small(path, 2 * 1024 * 1024))
                if not isinstance(previous, dict) or previous.get("schema") != report["schema"]:
                    raise ValueError("refusing to overwrite a non-report file")
            write_atomic(
                path,
                (json.dumps(report, sort_keys=True, indent=2, allow_nan=False) + "\n").encode(),
            )
        print(
            f"metrics={report['metrics']['rows']} logs={report['logs']['rows']} "
            f"incidents={report['events']['incident_count']} cycles={report['events']['cycles']} "
            f"functional_checks={report['passed']} production_eligible=False"
        )
        print("digest=" + report["digest"])
        return 0 if report["passed"] else 1
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        OverflowError,
        RecursionError,
        httpx.HTTPError,
    ) as exc:
        print(
            f"Public signal evaluation failed ({type(exc).__name__}): {str(exc)[:180]}",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
