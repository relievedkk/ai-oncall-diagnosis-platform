"""Offline evaluator. Do not use deployment credentials or read the application's .env."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from app.evaluation.field import MAX_BYTES, FieldError, compare, strict_loads, template


def _load(path: Path) -> dict:
    if not path.is_file():
        raise FieldError("需要本地 JSON 文件")
    with path.open("rb") as source:
        return strict_loads(source.read(MAX_BYTES + 1))


def _write(path: Path, result: dict):
    encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2).encode() + b"\n"
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as target:
        target.write(encoded)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="在隔离环境生成盲测模板，或在评分端比较冻结基线与候选结果"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("template", help="仅使用问题集生成空白回填模板")
    evaluate = commands.add_parser("compare", help="对相同的已复核案例进行配对评分")
    for group in (prepare, evaluate):
        group.add_argument("--questions", required=True, type=Path)
        group.add_argument("--output", required=True, type=Path, help="新文件路径，不覆盖已有文件")
    evaluate.add_argument("--answers", required=True, type=Path)
    evaluate.add_argument("--baseline", required=True, type=Path)
    evaluate.add_argument("--candidate", required=True, type=Path)
    evaluate.add_argument("--answers-digest", help="可选。核对从受信渠道保管的冻结答案摘要")
    args = parser.parse_args(argv)
    try:
        questions = _load(args.questions)
        if args.command == "template":
            result = template(questions)
            _write(args.output, result)
            print(f"已生成 {len(result['cases'])} 条回填模板")
            return 0
        answers = _load(args.answers)
        if args.answers_digest is not None and answers.get("digest") != args.answers_digest:
            raise FieldError("冻结答案摘要与受信记录不一致")
        result = compare(questions, answers, _load(args.baseline), _load(args.candidate))
        _write(args.output, result)
        summary = result["candidate"]
        state = summary["gate"]["state"]
        print(f"已交 {summary['submitted']}/{summary['total']}，样本及质量门槛 {state}")
        if state == "insufficient":
            return 3
        return 0 if state == "pass" else 1
    except FieldError as error:
        print(str(error), file=sys.stderr)
    except FileExistsError:
        print("输出文件已存在，请使用新路径", file=sys.stderr)
    except (OSError, ValueError):
        print("请核对输入、输出文件和目录权限", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
