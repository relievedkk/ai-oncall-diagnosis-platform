"""Recompute conservative production gates for a blind report JSON file."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.evaluation.accuracy_guard import build_guard_report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("report", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--minimum-cases", type=int, default=30)
    parser.add_argument("--required-rate", type=float, default=0.90)
    args = parser.parse_args()
    report = json.loads(args.report.read_text("utf-8"))
    guard = build_guard_report(
        report,
        minimum_cases=args.minimum_cases,
        required_rate=args.required_rate,
    )
    output = args.output or args.report.with_name(args.report.stem + ".guard.json")
    output.write_text(json.dumps(guard, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(guard, ensure_ascii=False, indent=2))
    print(f"wrote {output}")
    return 0 if guard["production_eligible"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
