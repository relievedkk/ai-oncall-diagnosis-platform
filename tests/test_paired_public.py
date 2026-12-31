"""Offline contract tests. All incidents, predictions and model usage are synthetic."""

import json
import sys
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.evaluation import paired_live as live, paired_public as public, public_incidents as catalog
from app.evaluation.field import FieldError
from oncall_ops import public_candidate


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")


@pytest.fixture
def fake_catalog(tmp_path, monkeypatch):
    """Keep the real cutoff implementation but never load real labels or predictions."""
    cutoff = date(2024, 1, 1)
    reports = {}
    cases = []
    for index in range(-1, 34):
        day = (cutoff + timedelta(days=index)).isoformat()
        reports[day] = {
            "url": "https://blog.github.com/news-insights/company-news/github-availability-report-january-2024/",
            "published": day,
        }
        cases.append(
            {
                "date": day,
                "report": day,
                "surfaces": ["synthetic"],
                "signals": ["slow"],
                "symptom": f"演练延迟 {index}",
                "cause": "never-share-cause",
                "component": "cache" if index < 0 else "queue",
                "mechanism": "hardware" if index < 0 else "software",
            }
        )
    data = {
        "publisher": "private-publisher",
        "cutoff": cutoff.isoformat(),
        "reports": reports,
        "cases": cases,
    }
    path = tmp_path / "catalog.json"
    save(path, data)
    monkeypatch.setattr(catalog, "CATALOG", path)
    monkeypatch.setattr(catalog, "CATALOG_DIGEST", catalog.digest(data))
    return data


@pytest.fixture
def prepared(fake_catalog, tmp_path, monkeypatch):
    history = [
        {
            k: fake_catalog["cases"][0][k]
            for k in ("symptom", "surfaces", "signals", "component", "mechanism")
        }
    ]
    monkeypatch.setattr(public, "HISTORY_DIGEST", public_candidate.digest(history))
    questions = catalog.questions(catalog.catalog()[2])
    monkeypatch.setattr(public_candidate, "QUESTIONS_DIGEST", questions["digest"])
    folder = tmp_path / "public-input"
    public.prepare(folder)
    # No live or resume step may consult a target answer key.
    monkeypatch.setattr(catalog, "catalog", lambda: pytest.fail("live process read the catalogue"))
    return folder


def test_no_early_incident_published_after_the_cutoff_can_be_a_reference(fake_catalog, monkeypatch):
    fake_catalog["reports"]["2023-12-31"]["published"] = "2024-01-01"
    save(catalog.CATALOG, fake_catalog)
    monkeypatch.setattr(catalog, "CATALOG_DIGEST", catalog.digest(fake_catalog))
    with pytest.raises(FieldError, match="重叠"):
        public.prepare(catalog.CATALOG.parent / "blocked")


def test_inputs_share_only_the_current_symptoms_and_use_prior_history(prepared):
    q = read(prepared / "questions.json")
    history = read(prepared / "history.json")
    assert len(q["cases"]) == 34 and len(history) == 1
    assert history == [
        {
            "symptom": "演练延迟 -1",
            "surfaces": ["synthetic"],
            "signals": ["slow"],
            "component": "cache",
            "mechanism": "hardware",
        }
    ]
    items, _ = live.inputs(prepared.parent, "public")
    for case, before, after in zip(q["cases"], items["before"], items["after"], strict=True):
        assert set(case) == {"id", "surfaces", "signals", "symptom"}
        assert case["id"] == before["id"] == after["id"]
        current = {k: case[k] for k in ("surfaces", "signals", "symptom")}
        assert json.loads(before["messages"][1]["content"]) == current
        assert json.loads(after["messages"][1]["content"]) == {
            "earlier_incidents": history,
            "current": current,
        }
        for item in (before, after):
            text = json.dumps(item["messages"])
            assert not any(
                secret in text
                for secret in (
                    item["id"],
                    "never-share-cause",
                    "private-publisher",
                    "github.com",
                    "2024-01-",
                )
            )
            assert [msg["role"] for msg in item["messages"]] == ["system", "user"]


def test_retrieval_is_bounded_and_ignores_unrelated_history():
    query = {"surfaces": ["x"], "signals": ["y"], "symptom": "gateway"}
    other = {"surfaces": ["a"], "signals": ["b"], "symptom": "timeout"}
    assert public.similar_incidents([other], query) == []
    assert public.similar_incidents([other] + [query] * 6, query) == [query] * 4


@pytest.mark.parametrize("part", ["questions", "history"])
def test_rehashed_input_changes_are_not_accepted(prepared, part):
    path = prepared / f"{part}.json"
    data = read(path)
    if part == "history":
        data[0]["component"] = "application"
    else:
        data["cases"][0]["cause"] = "leaked"
        del data["digest"]
        data["digest"] = public_candidate.digest(data)
    save(path, data)
    with pytest.raises(ValueError):
        public.public_items(prepared, "after")


@pytest.mark.parametrize("change", ["duplicate", "order", "unsafe", "partial"])
def test_protocol_rejects_invalid_pairs(prepared, change):
    items, _ = live.inputs(prepared.parent, "public")
    if change == "order":
        items["after"].reverse()
    else:
        for rows in items.values():
            if change == "partial":
                rows.pop()
            else:
                rows[1]["id"] = rows[0]["id"] if change == "duplicate" else "../bad"
    with pytest.raises(ValueError):
        live.protocol("public", items, "qwen-max")


def reply(content='{"component":"cache","mechanism":"query"}', finish="stop"):
    return SimpleNamespace(
        content=content,
        usage_metadata={"input_tokens": 12, "output_tokens": 7},
        response_metadata={"model_name": "qwen-max", "finish_reason": finish},
    )


@pytest.fixture
def client(monkeypatch):
    from app.config import config
    from app.core.llm_factory import llm_factory

    fake = SimpleNamespace(ainvoke=AsyncMock(return_value=reply()))
    monkeypatch.setattr(config, "dashscope_model", "qwen-max")
    monkeypatch.setattr(config, "dashscope_api_key", "offline-placeholder")
    monkeypatch.setattr(llm_factory, "create_chat_model", lambda **kwargs: fake)
    return fake


@pytest.mark.parametrize(
    "out",
    [
        reply(finish="length"),
        reply('{"component":"cache","component":"cache","mechanism":"query"}'),
        reply('{"component":"cache","mechanism":"invalid"}'),
        reply('{"component":"cache","mechanism":"query","confirmed":true}'),
        reply("not-json"),
        TimeoutError("private-provider-detail"),
    ],
)
async def test_bad_reply_is_metered_as_failure_without_raw_text(prepared, client, out):
    item = public.public_items(prepared, "before")[0]
    client.ainvoke.side_effect = [out]
    result = await live.predict(client, item, public.decode_public)
    assert result["state"] == "failed" and "prediction" not in result
    assert "private-provider-detail" not in json.dumps(result)
    assert "content" not in result and "error_type" in result
    if not isinstance(out, Exception):
        assert result["input_tokens"] == 12 and result["output_tokens"] == 7
    client.ainvoke.assert_awaited_once()


@pytest.mark.parametrize("reason", ["wrong_model", "unmetered", "invalid"])
async def test_failed_smoke_blocks_more_charges_even_after_restart(prepared, client, reason):
    response = reply()
    if reason == "wrong_model":
        response.response_metadata["model_name"] = "unexpected"
    elif reason == "unmetered":
        response.usage_metadata = {}
    else:
        response.content = "{}"
    client.ainvoke.return_value = response
    for phase in ("smoke", "full"):
        with pytest.raises(ValueError):
            await live.run_live(prepared.parent, "public", phase)
    client.ainvoke.assert_awaited_once()
    assert not (prepared.parent / "public" / "complete.json").exists()


async def test_smoke_full_resume_and_ambiguous_attempt_do_not_rebill(prepared, client):
    folder = prepared.parent
    base = folder / "public"
    await live.run_live(folder, "public", "smoke")
    await live.run_live(folder, "public", "smoke")
    assert client.ainvoke.await_count == 2
    plan = read(base / "frozen.json")
    assert plan["denominator"] == 34 and plan["max_attempts"] == 68
    await live.run_live(folder, "public", "full")
    await live.run_live(folder, "public", "full")
    assert client.ainvoke.await_count == 68
    completed = read(base / "complete.json")
    assert completed["protocol"] == public_candidate.digest(plan)
    assert len(completed["results"]) == 68
    for key, hashed in completed["results"].items():
        record = base / f"{key}.json"
        assert hashed == live.file_hash(record)
        assert record.with_suffix(".attempt").exists()
        prediction = read(record)["prediction"]
        assert prediction["confirmed"] is False and prediction["decision"] == "candidate"
    # Simulate a crash after acquiring an exclusive reservation but before saving.
    (base / f"before-{plan['ids'][0]}.json").unlink()
    with pytest.raises((FileExistsError, ValueError)):
        await live.run_live(folder, "public", "smoke")
    assert client.ainvoke.await_count == 68


@pytest.mark.parametrize("tamper", ["input", "plan"])
async def test_resume_detects_changes_before_new_requests(prepared, client, tamper):
    await live.run_live(prepared.parent, "public", "smoke")
    base = prepared.parent / "public"
    path = base / "frozen.json" if tamper == "plan" else next(base.glob("before-*.json"))
    record = read(path)
    record["temperature" if tamper == "plan" else "input_digest"] = "changed"
    save(path, record)
    with pytest.raises(ValueError):
        await live.run_live(prepared.parent, "public", "full")
    assert client.ainvoke.await_count == 2


async def test_broken_provider_stops_batch_and_keeps_reservations(prepared, client):
    client.ainvoke.side_effect = [
        reply(),
        reply(),
        *[TimeoutError("private-provider-detail") for _ in range(3)],
    ]
    for _ in range(2):
        with pytest.raises(RuntimeError, match="three failures"):
            await live.run_live(prepared.parent, "public", "smoke")
            await live.run_live(prepared.parent, "public", "full")
    assert client.ainvoke.await_count == 5
    assert not (prepared.parent / "public" / "complete.json").exists()


def test_paid_cli_is_opt_in(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["paired_live", "smoke", "--run", "test"])
    monkeypatch.setattr(live, "run_live", lambda *_: pytest.fail("unexpected model invocation"))
    with pytest.raises(SystemExit) as exc:
        live.main()
    assert exc.value.code == 2
