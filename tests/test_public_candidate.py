"""The isolated runner can submit only pinned anonymous public questions to a local model."""

import json

import httpx
import pytest

from app.evaluation import public_incidents as public
from oncall_ops import public_candidate as runner

MODEL = "example-1"


def test_input_is_the_exact_pinned_public_file(tmp_path):
    path = tmp_path / "in.json"
    q = public.artifact("questions")
    path.write_text(json.dumps(q), encoding="utf8")
    assert runner.load_questions(path)["cases"] == q["cases"]
    for kind in ("template", "reference", "report", "predictions"):
        path.write_text(json.dumps(public.artifact(kind)), encoding="utf8")
        with pytest.raises(ValueError):
            runner.load_questions(path)
    q["cases"][0]["symptom"] = "alternate"
    q.pop("digest")
    path.write_text(json.dumps({**q, "digest": public.digest(q)}), encoding="utf8")
    with pytest.raises(ValueError):
        runner.load_questions(path)
    assert (
        runner.main(
            [
                "--questions",
                str(path),
                "--model",
                MODEL,
                "--out",
                str(tmp_path / "bad"),
                "--port",
                "33001",
            ]
        )
        == 2
    )
    assert not (tmp_path / "bad").exists()


def reply():
    return {
        "model": MODEL,
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "content": json.dumps({"component": "cache", "mechanism": "configuration"})
                },
            }
        ],
    }


def test_model_must_return_a_complete_unambiguous_pair():
    q = public.artifact("questions")
    d = reply()
    assert runner.decision(q, d, MODEL)["component"] == "cache"
    for value in [
        "{}",
        '{"component":"cache","mechanism":"not-in-dictionary"}',
        '{"component":"cache","component":"network","mechanism":"hardware"}',
        '{"component":"cache","mechanism":"query","explanation":"never retained"}',
    ]:
        d["choices"][0]["message"]["content"] = value
        with pytest.raises(ValueError):
            runner.decision(q, d, MODEL)
    with pytest.raises(ValueError):
        runner.decision(q, reply(), "other-model")
    d = reply()
    d["choices"][0]["finish_reason"] = "length"
    with pytest.raises(ValueError):
        runner.decision(q, d, MODEL)


@pytest.mark.parametrize("fault", ["none", "redirect", "error", "wrong-model", "large", "timeout"])
async def test_no_annotation_or_creds_sent_and_failures_never_removed(fault):
    q = public.artifact("questions")
    sent = []

    async def local(req):
        assert (
            req.url.host == "127.0.0.1"
            and "cookie" not in req.headers
            and "authorization" not in req.headers
        )
        if req.url.path == "/v1/models" and req.method == "GET":
            return httpx.Response(
                200, json={"data": [{"id": MODEL}]}, headers={"Set-Cookie": "secret=ignore"}
            )
        assert req.method == "POST" and req.url.path == "/v1/chat/completions"
        data = json.loads(req.content)
        assert data["model"] == MODEL and data["temperature"] == 0
        record = json.loads(data["messages"][1]["content"])
        assert set(record) == {"surfaces", "signals", "symptom"}
        assert "http" not in str(data) and not any(r["id"] in str(data) for r in q["cases"])
        sent.append(record)
        if fault == "redirect":
            return httpx.Response(301, headers={"location": "https://invalid.invalid"})
        if fault == "error":
            return httpx.Response(500, content=b"sensitive-data")
        if fault == "large":
            return httpx.Response(200, content=b"x" * (runner.MAX_BODY + 1))
        if fault == "timeout":
            raise httpx.ReadTimeout("sensitive-data")
        if fault == "wrong-model":
            return httpx.Response(200, json={**reply(), "model": "private-model"})
        return httpx.Response(200, json=reply())

    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:3003", transport=httpx.MockTransport(local)
    ) as client:
        candidate, meta = await runner.run(q, MODEL, 5, client)
    assert len(candidate["cases"]) == 34 and meta["predictions_digest"] == public.digest(candidate)
    assert (
        not meta["production_eligible"]
        and "sensitive" not in str(meta)
        and "private-model" not in str(meta)
    )
    summary = public.evaluate(candidate)["summary"]
    if fault == "none":
        assert len(sent) == summary["diagnosed"] == 34 and meta["missing"] == meta["failed"] == 0
    else:
        assert len(sent) == summary["failed"] == meta["failed"] == 3
        assert summary["missing"] == meta["missing"] == 31
