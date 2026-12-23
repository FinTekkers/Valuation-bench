"""Fed P&L analyst template: two calculations, the comparison fixtures, the named mistakes and the
practice set, all offline.

The practice set is tasks/practice-fed-pnl (answers in answers/practice-fed-pnl), regenerated with

    .venv/bin/python -m valuation_bench.generate practice --out tasks/practice-fed-pnl \
        --answers answers/practice-fed-pnl

Failure messages name task ids, outputs and fixture years only.
"""
import gzip
import hashlib
import json
import re
import shutil
import socket
from datetime import date
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from valuation_bench import adapters, cli, generate
from valuation_bench.core import Instance, Output, Tolerance
from valuation_bench.grade import grade
from valuation_bench.prompt import render
from valuation_bench.templates import fed_pnl_analyst as F
from valuation_bench.templates.bonds import Redraw

ROOT = Path(__file__).resolve().parent.parent
TASKS = ROOT / "tasks" / "practice-fed-pnl"
ANSWERS = ROOT / "answers" / "practice-fed-pnl"
FIXTURES = ROOT / "tests" / "fixtures"
SOMA_PNL = json.loads((FIXTURES / "fed_pnl_soma_pnl.json").read_text())
AUDITED = json.loads((FIXTURES / "fed_pnl_audited.json").read_text())
AUDITED_LINES = ("interest_income_treasury", "treasury_gains_net", "unrealized_change")
YEARS = [str(y) for y in range(2011, 2026)]
WINDOWS = {w.id: w for w in F.practice_windows()}
LONG = "fed-pnl-2011-2025"
ALL = set(F.VARIANTS)
# The mistakes that move an answer in each window: the NY Fed bought or sold bills only in 2018-2019,
# in 2022-2023 small-value exercises and from December 2025, so the bill mistake is invisible elsewhere.
SURVIVE = {
    LONG: ALL,
    "fed-pnl-2011-09-to-2012-06": ALL - {"bill-discount-as-price"},
    "fed-pnl-2013-05-to-2014-04": ALL - {"bill-discount-as-price"},
    "fed-pnl-2020-03-to-2020-09": ALL - {"bill-discount-as-price"},
    "fed-pnl-2022-06-to-2023-05": ALL,
}
FORMULA = re.compile(r"[A-Za-z0-9_)]\s*[=×*/]\s*[A-Za-z0-9_(]|MV_end|MV_start|100 ×")
VALIDATOR = Draft202012Validator(json.loads((ROOT / "schema" / "task.schema.json").read_text()))


def load(d: Path) -> dict[str, dict]:
    return {p.stem: json.loads(p.read_text()) for p in sorted(d.glob("*.json"))}


TASK = load(TASKS)
ANSWER = load(ANSWERS)


def window_of(task: dict) -> F.Window:
    m = task["market"]
    return F.Window(date.fromisoformat(m["start_date"]), date.fromisoformat(m["end_date"]), task["id"])


def within(got: float, want: float, frac: float = 1.0) -> bool:
    return abs(got - want) <= F.TOL.allowance(want) * frac


# ------------------------------------------------------------------ metric 1: two calculations

@pytest.mark.parametrize("tid", sorted(WINDOWS))
def test_both_calculations_agree_and_parts_sum(tid):
    rec = ANSWER[tid]
    for o in F.OUTPUTS:
        assert within(rec["answers"][o], rec["check"][o], 0.1), f"{tid} {o}: calculations disagree"
    for calc in ("answers", "check"):  # each calculation on its own, against the total's tolerance
        a = rec[calc]
        assert within(sum(a[k] for k in F.PARTS), a["total_result"], 0.1), f"{tid} {calc}: parts do not sum"


@pytest.mark.parametrize("tid", sorted(WINDOWS))
def test_recompute_from_the_shipped_files_only(tid, tmp_path, monkeypatch):
    folder = tmp_path / "task"
    shutil.copytree(TASKS / "files" / tid, folder)
    monkeypatch.setattr(F, "DATA", tmp_path / "no-frozen-data")
    F._frozen.cache_clear()
    try:
        src = F.Source.task_folder(folder)
        got = F.replay(window_of(TASK[tid]), src=src)
    finally:
        F._frozen.cache_clear()
    for o in F.OUTPUTS:
        assert within(getattr(got, o), ANSWER[tid]["answers"][o], 0.1), f"{tid} {o}: not reproducible from its files"


def test_frn_and_mbs_rows_are_left_out():
    rows = [{"cusip": "A", "securityType": "NotesBonds"}, {"cusip": "B", "securityType": "FRNs"},
            {"cusip": "C", "securityType": "MBS"}, {"cusip": "D", "securityType": "Bills"},
            {"cusip": "E", "securityType": "TIPS"}]
    assert [r["cusip"] for r in F.keep_treasuries(rows)] == ["A", "D", "E"]
    assert all(r["securityType"] != "FRNs" for t in TASK for line in gzip.decompress(
        (TASKS / "files" / t / F.F_HOLDINGS).read_bytes()).splitlines() for r in json.loads(line)["soma"]["holdings"])
    assert "Floating rate notes and mortgage-backed securities are left out" in TASK[LONG]["question"]


def test_bill_operations_quote_a_discount_rate():
    assert F.bill_price(0.05, date(2020, 1, 2), date(2020, 4, 2)) == pytest.approx(99.98736111, abs=1e-8)
    e = F.Event(date(2020, 1, 2), "purchase", "X", 1e6, 0.05, bill_rate=True)
    assert F._Replay.price(SimpleReplay(), e) == pytest.approx(99.98736111, abs=1e-8)
    assert F._Replay.price(SimpleReplay(F.Conv(bill_discount_as_price=True)), e) == 0.05


class SimpleReplay:
    def __init__(self, conv=None):
        self.conv = conv or F.Conv()
        self.src = type("Src", (), {"secs": {"X": F.Sec("X", "bill", 0.0, date(2020, 4, 2))}})()


def mini_source(op_date: str, settle: str, price: str) -> F.Source:
    """One note held on 3 Nov 2010, bought again in an operation, priced on both Wednesdays."""
    row = {"asOfDate": "", "cusip": "912828AA0", "securityType": "NotesBonds", "maturityDate": "2015-11-15",
           "coupon": "2.0", "parValue": "1000000000", "inflationCompensation": "", "spread": ""}
    weekly = [{"soma": {"holdings": [{**row, "asOfDate": "2010-11-03"}]}},
              {"soma": {"holdings": [{**row, "asOfDate": "2010-11-10", "parValue": "1500000000"}]}}]
    op = {"operationId": "OR 1", "operationType": "Outright Coupon Purchase", "operationDirection": "P",
          "operationDate": op_date, "settlementDate": settle,
          "details": [{"cusip": "912828AA0", "parAmountAccepted": "500000000", "weightedAvgAccptPrice": price}]}
    px = "912828AA0,MARKET BASED NOTE,0.02,11/15/2015,,101.0,101.0,101.0\n"
    return F.Source(weekly, [op], [], {date(2010, 11, 3): px, date(2010, 11, 10): px}, [])


def test_operation_prices_are_na_before_12_nov_2010():
    w = F.Window(date(2010, 11, 3), date(2010, 11, 10))
    with pytest.raises(Redraw, match="NA"):
        F.replay(w, src=mini_source("2010-11-08", "2010-11-09", "NA"))
    with pytest.raises(Redraw, match="NA"):
        F.identity(w, src=mini_source("2010-11-08", "2010-11-09", "NA"))
    priced = F.replay(w, src=mini_source("2010-11-08", "2010-11-09", "101.0"))
    assert priced.market_value_end > priced.market_value_start


# ------------------------------------------------------------------ metric 2: the fixtures

def test_the_fixtures_prove_their_scope():
    assert list(SOMA_PNL["totals"]) == YEARS
    assert all(isinstance(v, float) for v in SOMA_PNL["totals"].values())  # one total a year, no parts
    assert "FIFO" in SOMA_PNL["scope"]
    assert list(AUDITED["years"]) == YEARS and tuple(AUDITED["lines"]) == AUDITED_LINES
    for y, lines in AUDITED["years"].items():
        assert tuple(lines) == AUDITED_LINES, y
        for k, line in lines.items():
            assert line["sources"] and all(s["pdf"].endswith(".pdf") and s["page"] > 0 for s in line["sources"]), (y, k)


def test_yearly_totals_match_soma_pnl_and_audited():
    totals = F.yearly_totals(2011, 2025)
    assert [str(y) for y in totals] == YEARS
    for y, got in totals.items():
        page = SOMA_PNL["totals"][str(y)]
        audited = sum(AUDITED["years"][str(y)][k]["value"] for k in AUDITED_LINES)
        assert abs(got - page) <= 5e9, f"{y}: {got / 1e9:.2f}bn vs /free/soma-pnl {page / 1e9:.2f}bn"
        assert abs(got - audited) <= 10e9, (f"{y}: {got / 1e9:.2f}bn vs audited {audited / 1e9:.2f}bn "
                                            f"(the sum of {', '.join(AUDITED_LINES)})")


# ------------------------------------------------------------------ metric 3: the named mistakes

@pytest.mark.parametrize("tid", sorted(WINDOWS))
def test_the_expected_mistakes_survive(tid):
    assert set(ANSWER[tid]["variants"]) == SURVIVE[tid], tid


@pytest.mark.parametrize("tid", sorted(WINDOWS))
def test_the_grader_names_each_mistake(tid):
    rec = ANSWER[tid]

    def reply(values):
        return "```json\n" + json.dumps({"answers": values}) + "\n```"
    right = grade(rec, reply(rec["answers"]))
    assert right.score == 1.0 and not any(o.diagnosis for o in right.outputs)
    for name, alt in rec["variants"].items():
        g = grade(rec, reply({**rec["answers"], **alt}))
        named = [o.name for o in g.outputs if not o.correct and o.diagnosis == name]
        assert named, f"{tid}: {name} is not named on any output"


# ------------------------------------------------------------------ metric 4: limits

def test_the_long_task_carries_its_limits():
    assert TASK[LONG]["limits"] == F.LIMITS_LONG
    for tid, t in TASK.items():
        assert not list(VALIDATOR.iter_errors(t)), tid
        assert t["limits"] == (F.LIMITS_LONG if tid == LONG else F.LIMITS_SHORT), tid


# ------------------------------------------------------------------ metric 5: ship and run offline

@pytest.fixture
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise OSError("network disabled in this test")
    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def test_practice_windows_match_the_shipped_tasks():
    assert set(TASK) == set(WINDOWS) == set(ANSWER)
    assert (WINDOWS[LONG].start, WINDOWS[LONG].end) == (date(2010, 12, 29), date(2025, 12, 31))
    short = [w for tid, w in WINDOWS.items() if tid != LONG]
    assert 3 <= len(short) <= 4
    for w in short:  # never 1 January to 31 December of one year
        assert (w.start, w.end) != (date(w.start.year, 1, 1), date(w.start.year, 12, 31)), w.id
        assert w.end - w.start < WINDOWS[LONG].end - WINDOWS[LONG].start, w.id
    for tid, t in TASK.items():
        assert (window_of(t).start, window_of(t).end) == (WINDOWS[tid].start, WINDOWS[tid].end), tid


def test_practice_tasks_regenerate_identically_offline(tmp_path, no_network):
    out, answers = tmp_path / "tasks" / "practice-fed-pnl", tmp_path / "answers" / "practice-fed-pnl"
    generate.main(["practice", "--out", str(out), "--answers", str(answers)])
    for shipped, again in ((TASKS, out), (ANSWERS, answers)):
        mine = sorted(p.relative_to(shipped) for p in shipped.rglob("*") if p.is_file())
        assert mine == sorted(p.relative_to(again) for p in again.rglob("*") if p.is_file())
        for rel in mine:
            if hashlib.sha256((shipped / rel).read_bytes()).digest() != hashlib.sha256((again / rel).read_bytes()).digest():
                pytest.fail(f"{rel} differs when regenerated", pytrace=False)


def test_practice_tasks_run_offline_and_see_only_their_files(tmp_path, monkeypatch, no_network):
    by_window = {(t["market"]["start_date"], t["market"]["end_date"]): tid for tid, t in TASK.items()}
    labels = [w["label"] for w in json.loads((F.DATA / "practice_windows.json").read_text())["windows"]]
    leaks = [str(round(v)) for v in SOMA_PNL["totals"].values()]
    leaks += [str(round(v["value"])) for y in AUDITED["years"].values() for v in y.values() if v["value"]]
    seen = {}

    def fake(adapter, prompt, track, workdir=None, **kw):
        tid = next(t for (a, b), t in by_window.items() if f"from {a} to {b}" in prompt)
        task = TASK[tid]
        names = sorted(p.name for p in Path(workdir).iterdir())
        assert names == sorted(f["name"] for f in task["files"]), tid
        for f in task["files"]:
            data = (Path(workdir) / f["name"]).read_bytes()
            assert data and hashlib.sha256(data).hexdigest() == f["sha256"], (tid, f["name"])
        assert '"answer"' not in prompt and not any(x in prompt for x in leaks + labels + [tid]), tid
        seen[tid] = kw
        return "```json\n" + json.dumps({"answers": ANSWER[tid]["answers"]}) + "\n```", {}

    monkeypatch.setattr(adapters, "run", fake)
    cli.main(["run", "--tasks", str(TASKS), "--adapter", "x:y", "--track", "analyst", "--out", str(tmp_path / "run")])
    summary = json.loads((tmp_path / "run" / "summary.json").read_text())
    assert summary["tasks"] == len(TASK) and summary["score"] == 100.0
    assert seen[LONG] == {"effort": None, "kit": "plain", "timeout": 3600, "max_calls": 40, "sandbox_s": 300}
    for tid in set(TASK) - {LONG}:
        assert seen[tid] == {"effort": None, "kit": "plain", "timeout": 1800, "max_calls": 24, "sandbox_s": 120}, tid


def test_task_files_carry_no_answers_formulas_or_fixtures():
    leaks = [str(round(v)) for v in SOMA_PNL["totals"].values()]
    for tid, t in TASK.items():
        assert set(t) <= {"id", "area", "level", "template", "instrument", "market", "question", "outputs",
                          "tracks", "files", "limits"}, tid
        assert all("answer" not in o for o in t["outputs"]), tid
        text = [t["question"], *(o.get("description", "") for o in t["outputs"]),
                *(f.get("description", "") for f in t["files"])]
        for s in text:
            assert not FORMULA.search(s), f"{tid}: a formula in {s[:60]!r}"
        prompt = render(t, "analyst")
        assert not any(x in prompt for x in leaks), tid
        for f in t["files"]:
            raw = (TASKS / "files" / tid / f["name"]).read_bytes()
            body = gzip.decompress(raw) if f["name"].endswith(".gz") else raw
            assert not any(x.encode() in body for x in leaks), (tid, f["name"])
            assert b"total_result" not in body and b"soma-pnl" not in body, (tid, f["name"])


# ------------------------------------------------------------------ guardrails: sets

def test_scored_draw_refuses_practice_windows(monkeypatch):
    w = WINDOWS["fed-pnl-2011-09-to-2012-06"]
    ds = F.window_dates()
    i, j = ds.index(w.start), ds.index(w.end)

    class Forced:
        def randrange(self, n):
            return i

        def randint(self, a, b):
            return j - i
    with pytest.raises(Redraw, match="practice window"):
        F.build(Forced(), "bonds-fed-pnl-analyst-x-000")


def _fake_instance(name):
    return Instance(name.replace(".", "-"), "bonds", 1, name, {}, {}, "q",
                    [Output("v", "USD", Tolerance("absolute", 1.0))], {"v": 1.0}, {"v": 1.0})


@pytest.mark.parametrize("which", ["dev", "test"])
@pytest.mark.parametrize("suite", ["all", "v0.2"])
def test_generate_leaves_the_template_out_of_dev_and_test(which, suite, tmp_path, monkeypatch):
    built = []

    def fake_generate(t, seed, i):
        built.append(t.name)
        return _fake_instance(t.name)

    monkeypatch.setattr(generate, "generate", fake_generate)
    generate.main([which, "--seed", "1", "--per-template", "1", "--suite", suite, "--out", str(tmp_path / which)])
    assert built and F.NAME not in built
    assert not any("fed-pnl" in p.name for p in (tmp_path / which).iterdir())


def test_the_v02_dev_set_keeps_its_templates(monkeypatch):
    shipped = {json.loads(p.read_text())["template"] for p in (ROOT / "tasks" / "dev-v0.2").glob("*.json")}
    assert set(generate.v02_templates()) == shipped


# dev-v0.2 tasks whose shipped draw was a redraw: the first draw was rejected when the set was built
# (the live valuation-service of the day) but is accepted offline, on main as on this branch.
REDRAWN_WHEN_SHIPPED = ("bonds-treasury-odd-coupon-hard-2027-002", "bonds-treasury-term-sheet-hard-2027-001",
                        "bonds-treasury-term-sheet-hard-2027-002")


def test_the_v02_dev_set_regenerates_byte_identical(tmp_path, monkeypatch, no_network):
    """`generate dev --suite v0.2` with the shipped seed rewrites the task and answer *.json files of
    tasks/dev-v0.2 and answers/dev-v0.2 byte for byte (each task pins its data files by sha256). Templates whose answers come from valuation-service are built from the recorded
    replies; one with no recorded reply is left out by name, never silently. A JSON file may differ
    only in the last digits of a float, a near-zero residue by under 1e-5 (numpy and QuantLib builds round
    differently; main does too)."""
    from valuation_bench import fintekkers
    monkeypatch.setenv("VB_FINTEKKERS", "replay")
    real, unrecorded = generate.generate, set()

    def offline(t, seed, i):
        try:
            return real(t, seed, i)
        except fintekkers.NotRecorded:
            unrecorded.add(t.name)
            return _fake_instance(f"unrecorded.{t.name}-{i}")

    monkeypatch.setattr(generate, "generate", offline)
    out, answers = tmp_path / "tasks" / "dev-v0.2", tmp_path / "answers" / "dev-v0.2"
    generate.main(["dev", "--seed", "2027", "--per-template", "3", "--suite", "v0.2", "--out", str(out),
                   "--answers", str(answers)])
    skip = tuple(n.replace(".", "-") + "-2027-" for n in unrecorded) + REDRAWN_WHEN_SHIPPED
    assert len(unrecorded) < len(generate.v02_templates()) // 2, sorted(unrecorded)
    for shipped, again in ((ROOT / "tasks" / "dev-v0.2", out), (ROOT / "answers" / "dev-v0.2", answers)):
        def files(d):
            # Task and answer *.json files only: set-level files (set.key, set.version) are not generated.
            return sorted(p.relative_to(d) for p in d.glob("*.json")
                          if not p.name.startswith(skip + ("unrecorded-",)))
        mine = files(shipped)
        assert mine and mine == files(again)
        for rel in mine:
            a, b = (shipped / rel).read_bytes(), (again / rel).read_bytes()
            if hashlib.sha256(a).digest() != hashlib.sha256(b).digest() and not (
                    rel.suffix == ".json" and same_but_float_noise(json.loads(a), json.loads(b))):
                pytest.fail(f"dev-v0.2 {rel} differs when regenerated", pytrace=False)


def same_but_float_noise(a, b) -> bool:
    if isinstance(a, float) or isinstance(b, float):
        return isinstance(a, (int, float)) and isinstance(b, (int, float)) and a == pytest.approx(b, rel=1e-12, abs=1e-5)
    if isinstance(a, dict) and isinstance(b, dict):
        return list(a) == list(b) and all(same_but_float_noise(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(same_but_float_noise, a, b))
    return type(a) is type(b) and a == b
