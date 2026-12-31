"""Replay one anonymized day of e-commerce traffic without distributing request logs."""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import httpx

from app.core.http_sli import parse_availability
from app.evaluation.signal_sources import _download, packed, read_small, sha, write_atomic
from app.services.catalog_schema import Availability

SOURCE_URL = (
    "https://zenodo.org/records/18895701/files/domain.access.log-20251208.anonymized.txt?download=1"
)
SOURCE = {
    "doi": "10.5281/zenodo.18895701",
    "author": "Grzegorz Chodak",
    "copyright": "Copyright 2026 Grzegorz Chodak",
    "title": "Online Shop Server Logs for Bot Traffic and Web Usage Analysis (Dec 2025) Anonymized",
    "license": "CC BY 4.0",
    "license_url": "https://creativecommons.org/licenses/by/4.0/",
    "changes": "Only aggregate counts by HTTP status and time. No individual requests retained.",
    "sha256": "d60f8cf9a907a7d70df201e8d931b5df6d3d384e21ed058551cc154089b84f59",
}
SOURCE_BYTES = 28_630_570
MINUTES_SHA256 = "48938d891b6e93cb71b37651030be4daa405d90fef9d41939f319849a66f56c5"
MINUTES = Path(__file__).with_name("public_http_minutes_v1.json")
START = "2025-12-07T00:00:03+01:00"
END = "2025-12-08T00:00:02+01:00"
FIRST = int(datetime.fromisoformat(START).timestamp())
LAST = int(datetime.fromisoformat(END).timestamp())
CODES = ("200", "206", "301", "302", "304", "401", "403", "404", "444", "499")
REQUESTS = 178_939
POLICY = Availability(counter="shop_http_requests_total")
# This pattern applies only to the exact, fixed input. The client fields,
# request, response size, referrer and User-Agent are never captured.
_FIELDS = re.compile(
    rb"^\S+ \S+ \S+ \[(07|08)/Dec/2025:([01]\d|2[0-3]):([0-5]\d):([0-5]\d) \+0100\] "
    rb'"[^"\r\n]*" ([1-5]\d\d) '
)


def project_rows(lines) -> list[list[int]]:
    """Use consecutive 60-second windows starting with the first request."""
    matrix = [[0] * len(CODES) for _ in range(1440)]
    index = {key.encode("ascii"): i for i, key in enumerate(CODES)}
    last = -1
    for line in lines:
        match = _FIELDS.match(line)
        if match is None or match[5] not in index:
            raise ValueError("unrecognized log entry or HTTP status")
        day, hour, minute, second = (int(match[i]) for i in range(1, 5))
        offset = ((day - 7) * 24 + hour) * 3600 + minute * 60 + second - 3
        if not 0 <= offset <= LAST - FIRST or offset < last:
            raise ValueError("request outside the published day or out of order")
        last = offset
        matrix[offset // 60][index[match[5]]] += 1
    return matrix


def projection(raw: bytes) -> dict:
    if len(raw) != SOURCE_BYTES or sha(raw) != SOURCE["sha256"]:
        raise ValueError("source size or digest differs")
    rows = project_rows(io.BytesIO(raw))
    if sum(map(sum, rows)) != REQUESTS:
        raise ValueError("incomplete request count")
    return _minute_document(rows)


def _minute_document(rows):
    return {
        "schema": "public-http-minutes-v1",
        "scope": "public",
        "production_eligible": False,
        "source": SOURCE,
        "start": START,
        "end_inclusive": END,
        "step_seconds": 60,
        "columns": list(CODES),
        "minutes": rows,
    }


def load_minutes() -> list[list[int]]:
    raw = json.loads(read_small(MINUTES, 128 * 1024))
    if sha(packed(raw)) != MINUTES_SHA256:
        raise ValueError("pinned minute counts differ")
    return raw["minutes"]


def check_remote(expected: list[list[int]]) -> None:
    """Re-aggregate in memory from the one fixed HTTPS URL. Never cache the raw file."""
    with httpx.Client(
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(45.0, connect=15.0),
        headers={
            "Accept-Encoding": "identity",
            "User-Agent": "OnCall-Public-HTTP-Validation/1.0 (offline service reliability testing)",
        },
    ) as client:
        generated = projection(_download(client, SOURCE_URL, SOURCE_BYTES))
    if generated["minutes"] != expected or sha(packed(generated)) != MINUTES_SHA256:
        raise ValueError("one or more traffic buckets differ from the public record")


def _summarize(minutes, end):
    counts = dict(zip(CODES, map(sum, zip(*minutes, strict=True)), strict=True))
    rows = [
        {"metric": {"status": code, "environment": "public-replay"}, "value": [end, str(value)]}
        for code, value in counts.items()
    ]
    result = parse_availability(
        {"status": "success", "data": {"resultType": "vector", "result": rows}}, POLICY
    )
    if result["state"] != "demo" or result.get("remaining") is not None:
        raise ValueError("traffic was not isolated from production budgets")
    summary = {
        "total": int(result["total"]),
        "classes": {k: int(v) for k, v in result["by_class"].items()},
        "closed_444": int(result["special_statuses"]["444"]),
        "closed_499": int(result["special_statuses"]["499"]),
    }
    if (
        summary["total"] != sum(counts.values())
        or summary["classes"]["4xx"] != sum(v for code, v in counts.items() if code.startswith("4"))
        or summary["classes"]["5xx"] != result["bad"]
        or summary["closed_444"] != counts["444"]
        or summary["closed_499"] != counts["499"]
    ):
        raise ValueError("HTTP aggregation did not preserve the original counts")
    return summary


def report(minutes) -> dict:
    if len(minutes) != 1440 or any(
        len(row) != len(CODES) or any(type(n) is not int or n < 0 for n in row) for row in minutes
    ):
        raise ValueError("invalid HTTP minute counts")
    if sha(packed(_minute_document(minutes))) != MINUTES_SHA256:
        raise ValueError("unexpected source, time range or status distribution")
    totals = _summarize(minutes, LAST)
    hours = [_summarize(minutes[i : i + 60], FIRST + (i + 60) * 60 - 1) for i in range(0, 1440, 60)]
    rates = [sum(row) for row in minutes]
    if totals["total"] != REQUESTS or sum(h["total"] for h in hours) != REQUESTS:
        raise ValueError("incomplete public traffic series")
    result = {
        "schema": "public-http-v1",
        "scope": "public",
        "production_eligible": False,
        "source": SOURCE,
        "minutes_sha256": MINUTES_SHA256,
        "start": START,
        "end_inclusive": END,
        "hours": hours,
        "day": totals,
        "peak_minute": max(rates),
        "minimum_minute": min(rates),
        "minute_count": len(rates),
        "passed": True,
    }
    return {**result, "digest": sha(packed(result))}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check-source",
        action="store_true",
        help="Fetch the CC BY 4.0 original from Zenodo and verify every bucket in memory.",
    )
    dest = parser.add_mutually_exclusive_group()
    dest.add_argument("--verify", type=Path, help="Compare against the bundled aggregate report.")
    dest.add_argument("--report", type=Path, help="Write a new aggregate JSON report.")
    args = parser.parse_args(argv)
    try:
        minutes = load_minutes()
        if args.check_source:
            check_remote(minutes)
        output = report(minutes)
        if args.report:
            path = args.report
            if path.exists() or path.is_symlink() or path.suffix.lower() != ".json":
                raise ValueError("choose an unused JSON report path")
            write_atomic(path, (json.dumps(output, sort_keys=True, indent=2) + "\n").encode())
        else:
            path = args.verify or Path("static/public-http-v1.json")
            if packed(json.loads(read_small(path, 128 * 1024))) != packed(output):
                print("HTTP report differs from the verified minute totals", file=sys.stderr)
                return 1
        print("CC BY 4.0, Grzegorz Chodak, DOI 10.5281/zenodo.18895701")
        print(
            f"requests={REQUESTS} minutes={len(minutes)} source_checked={args.check_source} production_eligible=False"
        )
        print("digest=" + output["digest"])
        return 0
    except (
        OSError,
        ValueError,
        httpx.HTTPError,
        TypeError,
        KeyError,
        OverflowError,
        RecursionError,
    ) as exc:
        print(
            f"Public HTTP replay failed ({type(exc).__name__}). Check inputs and paths.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
