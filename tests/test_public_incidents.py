"""Public incident benchmarks never contribute a production example or ask for credentials."""

import json
from copy import deepcopy

import pytest

from app.evaluation import field, public_incidents as public


def test_temporal_split_and_provenance():
    raw, history, targets = public.catalog()
    assert public.digest(raw) == public.CATALOG_DIGEST
    assert len(history) == 27 and len(targets) == 34
    assert max(x["published"] for x in history) < min(x["date"] for x in targets)
    assert len({x["date"] for x in history + targets}) == len(history) + len(targets)
    assert all(
        x["date"] <= x["published"]
        and x["cause"]
        and x["url"].startswith("https://blog.github.com/")
        for x in targets
    )
    assert len({x["url"] for x in targets}) == 18
    files = public.artifact("questions")
    assert all(set(r) == {"id", "surfaces", "signals", "symptom"} for r in files["cases"])
    assert "https://" not in json.dumps(files)
    assert not {r["id"] for r in files["cases"]}.intersection(r["id"] for r in history)
    with pytest.raises(field.FieldError):
        field.template(files)


def test_reference_run_is_reproducible_and_only_uses_past_records():
    result = public.evaluate()
    assert result["scope"] == "public" and result["production_eligible"] is False
    assert result == public.evaluate()
    historical_ids = {x["id"] for x in public.artifact("reference")["cases"]}
    assert all(
        link["id"] in historical_ids for row in result["cases"] for link in row["references"]
    )
    candidates = public.artifact("predictions")
    repeat = public.evaluate(candidates)
    assert repeat["summary"] == result["summary"]
    assert repeat["vs_retrieval"] == {
        "exact": result["summary"]["exact"],
        "improved": 0,
        "regressed": 0,
    }
    assert (
        public.evaluate(public.artifact("template"))["vs_retrieval"]["regressed"]
        == result["summary"]["exact"]["n"]
    )
    assert (
        result["summary"]["exact"]["n"]
        == result["baseline"]["exact"]["n"] + result["improved"] - result["regressed"]
    )
    assert sum(s["total"] for s in result["by_component"].values()) == 34


def test_recorded_local_predictions_can_be_rescored_but_never_count_as_production(
    monkeypatch, tmp_path
):
    report = public.artifact("model")
    assert not report["production_eligible"]
    assert report["summary"]["total"] == 34 and report["summary"]["exact"]["n"] == 2
    assert report["vs_retrieval"]["improved"] == 2 and report["vs_retrieval"]["regressed"] == 2
    assert report["execution"]["predictions_digest"] == report["predictions_digest"]
    assert report["execution"]["p95_ms"] > 0 and all(
        row["elapsed_ms"] > 0 for row in report["cases"]
    )
    assert public.main(["model", "--out", str(tmp_path / "loaded.json")]) == 0
    monkeypatch.setattr(public, "MODEL_RUN", tmp_path / "loaded.json")
    with pytest.raises(field.FieldError):
        public.model_report()


def test_missing_and_abstention_remain_in_denominator():
    prediction = public.artifact("template")
    prediction["cases"] = prediction["cases"][:3]
    prediction["cases"][0]["status"] = "failed"
    prediction["cases"][1]["status"] = "abstained"
    summary = public.evaluate(prediction)["summary"]
    assert (summary["failed"], summary["abstained"], summary["missing"]) == (1, 1, 32)
    assert summary["exact"]["d"] == 34 and summary["wrong_diagnosis"]["rate"] is None


@pytest.mark.parametrize(
    "bad", ["duplicate", "reference", "labels", "shape", "schema", "digest", "mixed", "misleading"]
)
def test_public_protocol_rejects_wrong_data(bad):
    pred = public.artifact("predictions")
    rows = pred["cases"]
    if bad == "duplicate":
        rows[0] = deepcopy(rows[1])
    if bad == "reference":
        rows[0]["id"] = public.artifact("reference")["cases"][0]["id"]
    if bad == "labels":
        rows[1]["component"] = ["bad"]
    if bad == "shape":
        rows[1]["notes"] = "free-text"
    if bad == "schema":
        pred["schema"] = "oncall.field.candidate.v1"
    if bad == "digest":
        pred["questions_digest"] = "a" * 64
    if bad == "mixed":
            rows[0]["status"] = "diagnosed"
    if bad == "misleading":
        pred["environment"] = "production"
    with pytest.raises(field.FieldError):
        public.evaluate(pred)


def test_immutable_source_and_exclusive_cli(tmp_path, monkeypatch):
    p = tmp_path / "set.json"
    p.write_text("{}")
    with monkeypatch.context() as ctx:
        ctx.setattr(public, "CATALOG", p)
        with pytest.raises(field.FieldError):
            public.catalog()
    assert public.main(["report", "--out", str(p)]) == 2 and p.read_text() == "{}"
    out = tmp_path / "out.json"
    pred = tmp_path / "pred.json"
    assert public.main(["template", "--out", str(pred)]) == 0
    assert public.main(["report", "--candidate", str(pred), "--out", str(out)]) == 3
    assert json.loads(out.read_text(encoding="utf8"))["summary"]["missing"] == 34
    p.write_text("x" * (public.MAX_SUBMISSION + 1))
    assert (
        public.main(["report", "--candidate", str(p), "--out", str(tmp_path / "large.json")]) == 2
    )
