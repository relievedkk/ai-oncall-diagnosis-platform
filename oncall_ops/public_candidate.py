"""Single-turn public blind evaluation against a local, explicitly named model.

Does not import the answer key, call the deployment, load .env or inspect enterprise records.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import sys
import time
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import httpx

from app.evaluation.field import strict_loads

QUESTIONS_DIGEST = "6839a2a29371084611e9f618daa9e171d03ce158c07b21340c2aafe5d60cf48d"
MAX_BODY = 128 * 1024
PROMPT = (
    "你是一名值班工程师。根据一条线上事故的用户可见症状，分别选择最可能的根因组件和故障机理。"
    "surfaces 是受影响的功能，signals 是症状类型，symptom 是用户看到的现象。"
    "症状可能是上游故障的连带影响。请从指定的英文枚举中各选一项，"
    "只输出含 component 和 mechanism 两个属性的 JSON 对象。这是强制选择测试，不能作为实际确诊。"
)
ABSTENTION_PROMPT = (
    "你是一名值班工程师。根据一条公开事故摘要和可见观测证据判断是否有足够证据作出候选诊断。"
    "surfaces 是受影响功能，signals 是症状类型，symptom 是用户看到的现象。"
    "metrics、logs、changes、dependencies 只代表当前可见证据，missing 表示不能从公开摘要得到的证据。"
    "只有证据支持时才选择 diagnose。证据不足、存在多个同样合理解释或缺少关键时序时必须选择 abstain。"
    "diagnose 时填写 component、mechanism 和 0 到 1 的 confidence。abstain 时 component 与 mechanism 必须为 null，"
    "confidence 必须反映对公开证据的把握，abstention_reason 必须说明缺少或冲突的证据。"
    "只输出指定 JSON，不要输出解释性文本。"
)
ENHANCED_PROMPT = (
    "你是一名值班工程师，采用两阶段诊断。先定位受影响组件，再判断故障机理。"
    "只有在至少引用两类观测证据，并且组件和机理都能被证据支持时才选择 diagnose。"
    "历史案例只用于形成候选和反例，不能把相似度当成现场事实。"
    "必须填写 evidence_refs、missing_evidence、disconfirming_evidence。"
    "组件和机理分别给出置信度，再给出整体 confidence。证据冲突或关键时序缺失时选择 abstain。"
    "只输出指定 JSON，不要输出解释性文本。"
)


def digest(value):
    raw = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return sha256(raw.encode()).hexdigest()


def load_questions(path):
    with path.open("rb") as f:
        raw = f.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise ValueError
    data = strict_loads(raw)
    supplied = data.pop("digest", None)
    if supplied != QUESTIONS_DIGEST or digest(data) != QUESTIONS_DIGEST:
        raise ValueError("Only the fixed public question set is accepted.")
    return data


def specification(q, abstention=False, enhanced=False):
    if enhanced:
        properties = {
            "decision": {"type": "string", "enum": ["diagnose", "abstain"]},
            "component": {"type": ["string", "null"], "enum": [*q["components"], None]},
            "mechanism": {"type": ["string", "null"], "enum": [*q["mechanisms"], None]},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "component_confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "mechanism_confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "evidence_refs": {"type": "array", "maxItems": 4, "items": {"type": "string"}},
            "missing_evidence": {"type": "array", "maxItems": 6, "items": {"type": "string"}},
            "disconfirming_evidence": {"type": "string", "maxLength": 200},
            "abstention_reason": {"type": "string", "maxLength": 240},
        }
        required = list(properties)
    elif abstention:
        properties = {
            "decision": {"type": "string", "enum": ["diagnose", "abstain"]},
            "component": {"type": ["string", "null"], "enum": [*q["components"], None]},
            "mechanism": {"type": ["string", "null"], "enum": [*q["mechanisms"], None]},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "abstention_reason": {"type": "string", "maxLength": 240},
        }
        required = list(properties)
    else:
        properties = {
            k: {"type": "string", "enum": list(q[k + "s"])} for k in ("component", "mechanism")
        }
        required = list(properties)
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "diagnosis",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


def payload(q, case, model, *, abstention=False, enhanced=False, evidence=None):
    labels = {k: q[k] for k in ("components", "mechanisms")}
    question = {k: case[k] for k in ("surfaces", "signals", "symptom")}
    prompt = ENHANCED_PROMPT if enhanced else (ABSTENTION_PROMPT if abstention else PROMPT)
    if abstention and evidence is not None:
        prompt += "\n观测证据 JSON：" + json.dumps(evidence, ensure_ascii=False, separators=(",", ":"))
    return {
        "model": model,
        "stream": False,
        "temperature": 0,
        "seed": 42,
        "max_tokens": 80,
        "messages": [
            {"role": "system", "content": prompt + json.dumps(labels, ensure_ascii=False)},
            {"role": "user", "content": json.dumps(question, ensure_ascii=False)},
        ],
        "response_format": specification(q, abstention=abstention or enhanced, enhanced=enhanced),
    }


async def exchange(client, timeout, data=None):
    async with asyncio.timeout(timeout):
        request = client.build_request(
            "GET" if data is None else "POST",
            "/v1/models" if data is None else "/v1/chat/completions",
            json=data,
            headers={"Accept-Encoding": "identity", "Cache-Control": "no-store"},
        )
        request.headers.pop("cookie", None)
        request.headers.pop("authorization", None)
        response = await client.send(request, stream=True, follow_redirects=False)
        try:
            if (
                response.status_code != 200
                or response.headers.get("content-encoding", "identity").lower() != "identity"
            ):
                raise ValueError
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                if len(raw) + len(chunk) > MAX_BODY:
                    raise ValueError
                raw.extend(chunk)
            return strict_loads(bytes(raw))
        finally:
            await response.aclose()


def decision(q, raw, model):
    if (
        raw.get("model") != model
        or type(raw.get("choices")) is not list
        or len(raw["choices"]) != 1
    ):
        raise ValueError
    choice = raw["choices"][0]
    if choice["finish_reason"] != "stop":
        raise ValueError
    result = strict_loads(choice["message"]["content"])
    if set(result) != {"component", "mechanism"} or any(
        type(result[k]) is not str or result[k] not in q[k + "s"] for k in result
    ):
        raise ValueError
    return result


async def run(q, model, timeout, client):
    listing = await exchange(client, timeout)
    if [item["id"] for item in listing["data"]] != [model]:
        raise ValueError("One matching local model must be loaded")
    start = datetime.now(UTC)
    cases = []
    metrics = []
    failures = 0
    inputs = [payload(q, row, model) for row in q["cases"]]
    for item, data in zip(q["cases"], inputs, strict=True):
        row = {"id": item["id"], "status": "missing", "component": None, "mechanism": None}
        cases.append(row)
        if failures >= 3:
            continue
        before = time.perf_counter()
        issue = None
        try:
            response = await exchange(client, timeout, data)
            row.update(status="diagnosed", **decision(q, response, model))
            failures = 0
        except (
            ValueError,
            IndexError,
            KeyError,
            TypeError,
            AttributeError,
            httpx.HTTPError,
            TimeoutError,
        ) as exc:
            failures += 1
            row["status"] = "failed"
            issue = (
                "timeout"
                if isinstance(exc, (TimeoutError, httpx.TimeoutException))
                else ("transport" if isinstance(exc, httpx.HTTPError) else "invalid_result")
            )
        metrics.append(
            {
                "id": item["id"],
                "elapsed_ms": round((time.perf_counter() - before) * 1000, 3),
                "status": row["status"],
                "error": issue,
            }
        )
    predictions = {
        "schema": "oncall.public.predictions.v1",
        "questions_digest": QUESTIONS_DIGEST,
        "cases": cases,
    }
    times = sorted(m["elapsed_ms"] for m in metrics)
    summary = {
        "schema": "oncall.public.execution.v1",
        "scope": "public",
        "production_eligible": False,
        "method": "local_forced_pair_v1",
        "model": model,
        "temperature": 0,
        "seed": 42,
        "started_at": start.isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
        "questions_digest": QUESTIONS_DIGEST,
        "predictions_digest": digest(predictions),
        "requests_digest": digest(inputs),
        "timeout_s": timeout,
        "total": len(cases),
        "failed": sum(m["status"] == "failed" for m in metrics),
        "missing": len(cases) - len(metrics),
        "p50_ms": times[math.ceil(len(times) * 0.5) - 1],
        "p95_ms": times[math.ceil(len(times) * 0.95) - 1],
        "requests": metrics,
    }
    return predictions, summary


async def execute(q, port, model, timeout):
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}",
        trust_env=False,
        follow_redirects=False,
        timeout=timeout,
    ) as client:
        return await run(q, model, timeout, client)


def main(argv=None):
    p = argparse.ArgumentParser(
        description="固定公开题库的本机单模型强制选择测试，禁止用作线上确诊"
    )
    p.add_argument("--questions", type=Path, required=True)
    p.add_argument("--model", required=True, help="本地服务返回的唯一模型标识")
    p.add_argument("--port", type=int, required=True, help="本机 127.0.0.1 上的模型端口")
    p.add_argument("--timeout", type=int, default=45, help="每次请求超时秒数，1 至 120")
    p.add_argument("--out", type=Path, required=True, help="新建目录，不覆盖原有文件")
    args = p.parse_args(argv)
    try:
        if (
            not 1024 <= args.port <= 65535
            or not 1 <= args.timeout <= 120
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}", args.model)
            or args.out.exists()
        ):
            raise ValueError
        q = load_questions(args.questions)
        predictions, summary = asyncio.run(execute(q, args.port, args.model, args.timeout))
        args.out.mkdir(mode=0o700)
        for key, data in (("predictions", predictions), ("execution", summary)):
            with (args.out / f"{key}.json").open("x", encoding="utf8") as handle:
                json.dump(data, handle, ensure_ascii=False, allow_nan=False, indent=2)
                handle.write("\n")
        print(
            f"公开盲测共 {summary['total']} 题，失败 {summary['failed']}，漏交 {summary['missing']}，结果仅限离线对照"
        )
        return 3 if summary["failed"] or summary["missing"] else 0
    except (
        ValueError,
        IndexError,
        KeyError,
        TypeError,
        AttributeError,
        httpx.HTTPError,
        TimeoutError,
        OSError,
    ):
        print("执行失败，请检查固定题库、唯一模型、回环端口或输出目录。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
