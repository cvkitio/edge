"""The monthly benchmark's spending: what it screens, and that it stops before its budget. No paid calls:
vision.verify, the price list and the key's credit are all stubbed."""

import json

import pytest

from cvkit_verify import vision
from evals import monthly, run

# USD per call, roughly last month's measured screen costs
PRICES = {"dear/a": 0.0086, "dear/b": 0.0053, "cheap/a": 0.0004, "cheap/b": 0.0002, "cheap/c": 0.0001}


@pytest.fixture
def no_network(monkeypatch, tmp_path):
    calls = []

    def verify(key, model, jpeg, claim, session=None, **kw):
        calls.append(model)
        return vision.Verdict(model=model, ok=True, real=True, label="person", people=1, cost=PRICES[model],
                              seconds=1.0, description="stub")

    monkeypatch.setattr(vision, "verify", verify)
    monkeypatch.setattr(run, "pricing", lambda: {m: (c / 2200 / 1.5 * 0.9, 0.0) for m, c in PRICES.items()})
    monkeypatch.setattr(monthly, "remaining_credit", lambda key: 4.5)
    monkeypatch.setattr(monthly, "tell_admin", lambda title, text: calls.append(("admin", title)))
    monkeypatch.setenv("CVKIT_RESULTS", str(tmp_path / "results"))
    return calls


def cases(n):
    return [{"id": f"c{i:03d}", "jpeg": b"", "source": "site", "camera": "cam",
             "claim": {"label": "person", "confidence": 0.9, "bbox": [0, 0, 1, 1]},
             "truth": {"real": i % 4 != 0, "labels": ["person"], "people": 1}} for i in range(n)]


def test_run_stops_before_the_cap_with_calls_in_flight(no_network):
    res = run.run("k", ["dear/a"], cases(200), 1, max_usd=0.5, workers=16, log=lambda *_: None)
    spent = sum(r["cost"] for r in res)
    assert spent < 0.5
    assert 0 < len(res) < 200                  # stopped, cleanly, part way


def test_run_makes_every_call_under_the_cap(no_network):
    res = run.run("k", ["cheap/a"], cases(50), 2, max_usd=1.0, workers=8, log=lambda *_: None)
    assert len(res) == 100


def test_screen_skips_models_too_dear_to_be_finalists(no_network, tmp_path):
    cfg = run.load_models()
    keep = monthly.worth_screening(list(PRICES), cfg, tmp_path / "none")
    assert keep == ["cheap/a", "cheap/b", "cheap/c"]


def test_measured_cost_beats_the_estimate(no_network, tmp_path):
    d = tmp_path / "results"
    d.mkdir()
    rows = [{"model": "cheap/a", "cost": 0.002}]      # last month it turned out dear
    (d / "2026-12-31-2016.json").write_text(json.dumps({"screen": {"summary": rows}}))
    keep = monthly.worth_screening(["cheap/a", "cheap/b"], run.load_models(), d)
    assert keep == ["cheap/b"]


def test_two_stage_stays_near_target(no_network):
    cfg = run.load_models()
    rec = monthly.two_stage("k", list(PRICES), cases(293), cfg, budget=3.0)
    assert "dear/a" not in no_network and "dear/b" not in no_network
    assert rec["spent"] <= 3.0
    assert "partial" not in rec
    assert rec["repeats"] == 3


def test_two_stage_marks_a_cut_short_run_partial(no_network):
    cfg = run.load_models()
    rec = monthly.two_stage("k", ["cheap/a", "cheap/b"], cases(293), cfg, budget=0.1)
    assert rec["spent"] <= 0.1                   # never over the budget (rounded to 4 places)
    assert rec["partial"]["calls"] < rec["partial"]["planned"]
    assert "Partial run" in run.markdown(rec)


def test_partial_run_leaves_model_and_public_report_alone(no_network, monkeypatch, tmp_path):
    cdir = tmp_path / "cases"
    (cdir / "images").mkdir(parents=True)
    cs = cases(40)
    for c in cs:
        c["image"] = f"images/{c['id']}.jpg"
        (cdir / c["image"]).write_bytes(b"x")
        del c["jpeg"]
    (cdir / "cases.json").write_text(json.dumps({"cases": cs}))
    monkeypatch.setenv("CVKIT_CASES", str(cdir))
    monkeypatch.setenv("CVKIT_PAGE_DIR", str(tmp_path / "page"))
    monkeypatch.setenv("CVKIT_PUBLIC_DIR", str(tmp_path / "public"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "stub")
    monkeypatch.setattr(monthly, "remaining_credit", lambda key: 0.01)      # budget: 90% of a cent
    cfg = {**run.load_models(), "candidates": list(PRICES)}
    monkeypatch.setattr(run, "load_models", lambda: cfg)
    monkeypatch.setattr(monthly.publish, "write", lambda rec, d: d)
    monkeypatch.setattr(monthly.report, "write", lambda *a: pytest.fail("public report written for a partial run"))
    monkeypatch.setattr(monthly, "set_model", lambda m: pytest.fail("model changed on a partial run"))
    monthly.main(["--final-only", "cheap/a"])         # 40 calls at $0.0004 > $0.009
    assert ("admin", "cvkit vision benchmark partial") in no_network
    recs = list((tmp_path / "results").glob("20*.json"))
    assert len(recs) == 1 and json.loads(recs[0].read_text())["partial"]
