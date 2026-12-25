import random

import pytest

from valuation_bench.core import (
    Disagreement,
    Instance,
    Output,
    Template,
    Tolerance,
    agree,
    generate,
)
from valuation_bench.grade import extract_answers, grade

TOL = Tolerance("absolute", 0.01)


def _inst(a, b, tol=TOL):
    return Instance("t-1", "bonds", 1, "x", {}, {}, "q", [Output("v", "USD", tol)], {"v": a}, {"v": b},
                    variants={"wrong-daycount": {"v": a + 1.0}})


def test_tolerances():
    assert Tolerance("absolute", 0.01).ok(1.005, 1.0)
    assert not Tolerance("absolute", 0.01).ok(1.02, 1.0)
    assert Tolerance("relative", 0.001).ok(1000.9, 1000)
    assert Tolerance("bp", 0.5).ok(5.004, 5.0, "%") and not Tolerance("bp", 0.5).ok(5.006, 5.0, "%")
    assert Tolerance("bp", 0.5).ok(0.05004, 0.05, "")


def test_relative_tolerance_with_an_absolute_floor():
    t = Tolerance("relative", 1e-3, floor=1e-4)
    assert t.ok(0.00005, 0.0) and not t.ok(0.0002, 0.0)
    assert t.ok(100.09, 100.0) and t.to_json() == {"kind": "relative", "value": 1e-3, "floor": 1e-4}


def test_agree_needs_a_tenth_of_tolerance():
    agree(_inst(1.0, 1.0009))
    with pytest.raises(Disagreement):
        agree(_inst(1.0, 1.002))


def test_generate_rejects_disagreeing_draws_then_succeeds():
    calls = []

    def build(rng: random.Random, iid: str):
        calls.append(iid)
        return _inst(1.0, 5.0 if len(calls) < 3 else 1.0)

    inst = generate(Template("bonds.demo", "bonds", 1, build), seed=1, idx=0)
    assert inst.answers["v"] == 1.0 and len(calls) == 3


def test_extract_takes_the_last_valid_block():
    reply = 'x ```json\n{"answers": {"v": 1}}\n``` then ```json\n{"answers": {"v": 2}}\n```'
    assert extract_answers(reply) == {"v": 2}
    assert extract_answers("no block") is None


def test_grade_scores_and_diagnoses():
    rec = _inst(10.0, 10.0).answer_json()
    assert grade(rec, '```json\n{"answers": {"v": 10.004}}\n```').score == 1.0
    r = grade(rec, '```json\n{"answers": {"v": 11.0}}\n```')
    assert r.score == 0.0 and r.outputs[0].diagnosis == "wrong-daycount"
    r = grade(rec, '```json\n{"answers": {"v": 1000}}\n```')
    assert r.outputs[0].diagnosis == "scale-x100"
    r = grade(rec, "I think it's ten")
    assert not r.parsed and r.score == 0.0


def test_two_variants_both_named():
    rec = _inst(10.0, 10.0).answer_json()
    rec["variants"] = {"short_sign_lost": {"v": -10.0}, "par_as_zero": {"v": 11.0},
                       "contracts_as_shares": {"v": -10.004}}
    r = grade(rec, '```json\n{"answers": {"v": -10.0}}\n```').outputs[0]
    assert not r.correct
    assert r.diagnoses == ["short_sign_lost", "contracts_as_shares"]
    assert r.diagnosis == "short_sign_lost"
    r = grade(rec, '```json\n{"answers": {"v": 10.0}}\n```').outputs[0]
    assert r.correct and r.diagnosis is None and r.diagnoses == []


def test_cli_limit_and_errors_are_never_scored(monkeypatch, tmp_path):
    import json as _json

    from valuation_bench import adapters, cli

    tdir = tmp_path / "tasks" / "dev"
    tdir.mkdir(parents=True)
    for i in range(3):
        (tdir / f"t{i}.json").write_text(_json.dumps({
            "id": f"t{i}", "area": "bonds", "level": 1, "template": "bonds.x", "instrument": {}, "market": {},
            "question": "q", "outputs": [{"name": "v", "unit": "USD",
                                          "tolerance": {"kind": "absolute", "value": 0.01}, "answer": 1.0}]}))

    def fake(adapter, prompt, track, **kw):
        raise adapters.LimitHit("You've hit your session limit")

    monkeypatch.setattr(adapters, "run", fake)
    out = tmp_path / "run"
    with pytest.raises(SystemExit) as e:
        cli.main(["run", "--tasks", str(tdir), "--adapter", "x:y", "--track", "closed-book", "--out", str(out)])
    assert e.value.code == 3
    assert not (out / "replies.jsonl").exists() and not (out / "summary.json").exists()


def test_cli_scores_a_task_that_times_out_twice_as_no_answer(monkeypatch, tmp_path):
    import json as _json
    import subprocess

    from valuation_bench import adapters, cli

    tdir = tmp_path / "tasks" / "dev"
    tdir.mkdir(parents=True)
    (tdir / "t0.json").write_text(_json.dumps({
        "id": "t0", "area": "bonds", "level": 1, "template": "bonds.x", "instrument": {}, "market": {},
        "question": "q", "outputs": [{"name": "v", "unit": "USD",
                                      "tolerance": {"kind": "absolute", "value": 0.01}, "answer": 1.0}]}))

    def slow(adapter, prompt, track, **kw):
        raise subprocess.TimeoutExpired("muse", 900)

    monkeypatch.setattr(adapters, "run", slow)
    out = tmp_path / "run"
    args = ["run", "--tasks", str(tdir), "--adapter", "x:y", "--track", "closed-book", "--out", str(out)]
    with pytest.raises(SystemExit):  # first timeout: retried later, not scored
        cli.main(args)
    cli.main(args)  # second timeout: scored as no answer
    summary = _json.loads((out / "summary.json").read_text())
    assert summary["tasks"] == 1 and summary["score"] == 0.0


def test_cli_scores_output_cap_twice_as_no_answer(monkeypatch, tmp_path):
    import json as _json

    from valuation_bench import adapters, cli

    tdir = tmp_path / "tasks" / "dev"
    tdir.mkdir(parents=True)
    (tdir / "t0.json").write_text(_json.dumps({
        "id": "t0", "area": "rates-fx", "level": 2, "template": "rates-fx.x", "instrument": {}, "market": {},
        "question": "q", "outputs": [{"name": "v", "unit": "%",
                                      "tolerance": {"kind": "bp", "value": 0.1}, "answer": 1.0}]}))

    def capped(adapter, prompt, track, **kw):
        raise adapters.NoAnswer("response exceeded the 32000 output token maximum")

    monkeypatch.setattr(adapters, "run", capped)
    out = tmp_path / "run"
    args = ["run", "--tasks", str(tdir), "--adapter", "x:y", "--track", "closed-book", "--out", str(out)]
    with pytest.raises(SystemExit):
        cli.main(args)
    cli.main(args)
    assert _json.loads((out / "summary.json").read_text())["score"] == 0.0


def test_data_tasks_run_only_on_the_analyst_track_with_their_files(monkeypatch, tmp_path):
    import json as _json
    from pathlib import Path

    from valuation_bench import adapters, cli

    tdir = tmp_path / "tasks" / "dev"
    (tdir / "files" / "d0").mkdir(parents=True)
    (tdir / "files" / "d0" / "holdings.csv").write_text("cusip,par\nX,100\n")
    out = {"name": "v", "unit": "USD", "tolerance": {"kind": "absolute", "value": 0.01}, "answer": 100.0}
    (tdir / "d0.json").write_text(_json.dumps({
        "id": "d0", "area": "bonds", "level": 4, "template": "bonds.x", "tracks": ["analyst"],
        "files": [{"name": "holdings.csv"}], "instrument": {}, "market": {}, "question": "q", "outputs": [out]}))
    (tdir / "t0.json").write_text(_json.dumps({
        "id": "t0", "area": "bonds", "level": 1, "template": "bonds.x", "instrument": {}, "market": {},
        "question": "q", "outputs": [out]}))
    seen = {}

    def answer(adapter, prompt, track, workdir=None, **kw):
        seen[(track, "holdings.csv" in prompt)] = workdir and (Path(workdir) / "holdings.csv").read_text()
        return '```json\n{"answers": {"v": 100}}\n```', {}

    monkeypatch.setattr(adapters, "run", answer)
    cli.main(["run", "--tasks", str(tdir), "--adapter", "x:y", "--track", "closed-book", "--out", str(tmp_path / "cb")])
    assert _json.loads((tmp_path / "cb" / "summary.json").read_text())["tasks"] == 1  # data task skipped
    cli.main(["run", "--tasks", str(tdir), "--adapter", "x:y", "--track", "tool-use", "--out", str(tmp_path / "an")])
    summary = _json.loads((tmp_path / "an" / "summary.json").read_text())
    assert summary["tasks"] == 2 and summary["track"] == "analyst"  # old name accepted, recorded as analyst
    assert seen[("analyst", True)] == "cusip,par\nX,100\n"


def test_task_limits_reach_the_adapter_through_cli_run(monkeypatch, tmp_path):
    import json as _json
    import shutil
    from pathlib import Path

    from jsonschema import Draft202012Validator

    from valuation_bench import adapters, cli

    root = Path(__file__).resolve().parent.parent
    long_id, dev_id = "fed-pnl-2011-2025", "bonds-accrued-interest-2027-000"
    long_task = _json.loads((root / "tasks" / "practice-fed-pnl" / f"{long_id}.json").read_text())
    schema = _json.loads((root / "schema" / "task.schema.json").read_text())
    assert not list(Draft202012Validator(schema).iter_errors(long_task))
    tdir, adir = tmp_path / "tasks" / "mixed", tmp_path / "answers-mixed"
    shutil.copytree(root / "tasks" / "practice-fed-pnl" / "files" / long_id, tdir / "files" / long_id)
    adir.mkdir()
    for d, tid in (("practice-fed-pnl", long_id), ("dev-v0.2", dev_id)):
        shutil.copy(root / "tasks" / d / f"{tid}.json", tdir / f"{tid}.json")
        shutil.copy(root / "answers" / d / f"{tid}.json", adir / f"{tid}.json")
    import inspect
    defaults = {k: v.default for k, v in inspect.signature(adapters.run).parameters.items()}
    assert (defaults["timeout"], defaults["max_calls"], defaults["sandbox_s"]) == (900, 12, 60)
    seen = {}

    def record(adapter, prompt, track, workdir=None, **kw):
        seen["long" if "SOMA" in prompt else "dev"] = kw
        return "no answer", {}

    monkeypatch.setattr(adapters, "run", record)
    cli.main(["run", "--tasks", str(tdir), "--answers", str(adir), "--adapter", "x:y", "--track", "analyst",
              "--out", str(tmp_path / "run")])
    assert seen["long"] == {"effort": None, "kit": "plain", "timeout": 3600, "max_calls": 40, "sandbox_s": 300}
    assert seen["dev"] == {"effort": None, "kit": "plain"}  # no limits: adapters.run's defaults (12 calls, 900 s, 60 s)
