"""Option moves ("prices move"): the attribution ladder in both truths (metric 1),
scenario labels (metric 2), truth agreement on greeks and hedges (metric 3), the practice set in
both kits with option books unchanged (metric 4), the grader (metric 5) and the guardrails.

The practice set is tasks/practice-options-moves (answers in answers/practice-options-moves):

    python -m valuation_bench.generate practice --kind options-moves \\
        --out tasks/practice-options-moves --answers answers/practice-options-moves

Every option moves rung is a full revaluation by both VB-18 engines, a few minutes for the set;
`options_moves.evaluate` caches each (task, engine) for the session, so the regeneration test
and the ladder tests share one build.
"""
import dataclasses
import hashlib
import json
import math
import socket
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

from valuation_bench import adapters, cli, core, generate, kits
from valuation_bench.american import engine_crr, engine_ql, inputs
from valuation_bench.american.inputs import Greeks
from valuation_bench.core import Tolerance
from valuation_bench.grade import grade
from valuation_bench.templates import options_moves as M
from valuation_bench.templates import options_portfolio as BOOKS

ROOT = Path(__file__).resolve().parent.parent
TASKS = ROOT / "tasks" / "practice-options-moves"
ANSWERS = ROOT / "answers" / "practice-options-moves"
BOOK_TASKS, BOOK_ANSWERS = ROOT / "tasks" / "practice-options", ROOT / "answers" / "practice-options"
SPECS = {f"options-portfolio-moves-practice-{s.id}": s for s in M.specs()}
ROLL = "options-portfolio-moves-practice-camelot-2025-09-30-roll"
LOT1 = "options-portfolio-moves-practice-camelot-2025-09-30-stock-up-10"  # AKAM, 1 share a lot
ENGINES = (engine_ql, engine_crr)


def _load(d: Path) -> dict:
    return {p.stem: json.loads(p.read_text()) for p in sorted(d.glob("*.json"))}


TASK, ANSWER = _load(TASKS), _load(ANSWERS)


def _reply(answers: dict) -> str:
    return "```json\n" + json.dumps({"answers": answers}) + "\n```"


@pytest.fixture
def no_network(monkeypatch):
    def refuse(*a, **k):
        raise OSError("network disabled in this test")
    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def test_the_shipped_set_is_the_move_list():
    assert set(TASK) == set(ANSWER) == set(SPECS)
    assert any(not s.move.scenario for s in SPECS.values())  # at least one real quarter end


# --- metric 1: the parts add up, each a rounded rung difference in ORDER ----------------------

@pytest.mark.parametrize("tid", sorted(SPECS))
def test_parts_sum_to_total_in_both_truths(tid):
    rec = ANSWER[tid]
    for side in ("answers", "check"):
        parts = [Decimal(str(rec[side][f"pnl_{k}"])) for k in M.ORDER]
        assert sum(parts) == Decimal(str(rec[side]["pnl_total"])), (tid, side)
        assert all(p == p.quantize(M.CENT) for p in parts)
    for engine, side in zip(ENGINES, ("answers", "check")):
        ev = M.evaluate(SPECS[tid], engine)
        assert len(ev.values) == len(M.ORDER) + 1
        for i, k in enumerate(M.ORDER):
            want = M.round_cent(ev.values[i + 1] - ev.values[i])
            assert ev.parts[f"pnl_{k}"] == want == Decimal(str(rec[side][f"pnl_{k}"])), (tid, k)
    q = TASK[tid]["question"]
    assert "full revaluation, in this order: stock, vol, time, rates" in q
    assert "pnl_total as the sum of the four rounded parts" in q


@pytest.mark.parametrize("engine", ENGINES, ids=lambda e: e.NAME)
def test_ex_dividend_leaves_the_schedule_in_the_stock_step(engine):
    """Chevron goes ex on 2025-12-19, between the roll's dates. A hand-built ladder that drops
    it in the stock step and holds the curve by tenor in the time step gives the same parts."""
    spec = SPECS[ROLL]
    ev = M.evaluate(spec, engine)
    start = inputs.load_book(BOOKS.MARKET_DIR / f"{spec.book}.json")
    end = inputs.load_book(BOOKS.MARKET_DIR / f"{spec.move.to_extract}.json")
    gone = M.went_ex(start, end.valuation_date)
    assert [(t, [d.ex_date.isoformat() for d in ds]) for t, ds in gone.items()] == [("CVX", ["2025-12-19"])]
    divs = {t: tuple(d for d in ds if d.ex_date.isoformat() != "2025-12-19")
            for t, ds in start.dividends.items()}
    stocks = {t: inputs.Stock(t, end.stocks[t].spot, s.shares) for t, s in start.stocks.items()}
    by_hand1 = dataclasses.replace(start, stocks=stocks, dividends=divs)
    par = tuple(inputs.ParYield(p.tenor, inputs.pillar_date(end.valuation_date, p.tenor), p.yield_pct)
                for p in start.par_yields)
    by_hand3 = dataclasses.replace(by_hand1, valuation_date=end.valuation_date, par_yields=par,
                                   curve=inputs.bootstrap_par(end.valuation_date, list(par)))

    def value(book, vols):
        return sum(engine.price(p.option, book.stocks[p.ticker].spot, v, book.curve,
                                book.option_dividends(p)) * p.multiplier * p.contracts
                   for p, v in zip(book.positions, vols)) + sum(s.shares * s.spot for s in book.stocks.values())

    v0 = [iv for iv, _ in BOOKS.solve(start, engine)]
    v4 = ev.rungs[-1].vols
    v1, v3 = value(by_hand1, v0), value(by_hand3, v4)
    assert ev.parts["pnl_stock"] == M.round_cent(v1 - ev.values[0])
    assert ev.parts["pnl_time"] == M.round_cent(v3 - ev.values[2])
    cvx = next(p for p in start.positions if p.ticker == "CVX")
    # the time step holds no dividend jump: the schedule is the same either side of it
    assert ev.rungs[2].book.option_dividends(cvx) == ev.rungs[3].book.option_dividends(cvx)
    assert len(start.option_dividends(cvx)) == len(ev.rungs[1].book.option_dividends(cvx)) + 1
    q = TASK[ROLL]["question"]
    assert "leaves the schedule in this step, because the end close is already ex-dividend" in q
    assert "this step holds no dividend jump" in q and "leaves out dividends paid on shares" in q


# --- metric 2: every move that is not a real quarter end is a labelled scenario ---------------

@pytest.mark.parametrize("tid", sorted(SPECS))
def test_non_roll_tasks_are_labelled_scenario(tid):
    task, spec = TASK[tid], SPECS[tid]
    m, q = task["market"], task["question"]
    assert m["scenario"] is spec.move.scenario and m["move"]["kind"] == spec.move.kind
    assert m["order"] == ["stock", "vol", "time", "rates"]
    assert "full revaluation" in q and "in this order: stock, vol, time, rates" in q
    if spec.move.scenario:
        assert m["move"]["label"] in q and m["move"]["size"] in q
        size = m["move"]["size"]
        assert size in {"+10%", "-10%", "+25bp", "-25bp"}, size
        assert ("stock " + size if size.endswith("%") else "par yields " + size) == m["move"]["label"]
        assert "labelled scenario, not a real price" in q
    else:
        start, end = (json.loads((BOOKS.MARKET_DIR / f"{s}.json").read_text())
                      for s in (spec.book, spec.move.to_extract))
        assert M.roll_eligible(start, end)
        assert "real quarter-end move" in q and "scenario" not in q


# --- metric 3: the two truths agree on every greek and hedge; exact key set -------------------

@pytest.mark.parametrize("tid", sorted(SPECS))
def test_truths_agree_on_greeks_and_hedge(tid):
    rec, task = ANSWER[tid], TASK[tid]
    keys = []
    for when in ("before", "after"):
        keys += [f'{p["output_prefix"]}.{g}_{when}' for p in task["instrument"]["positions"]
                 for g in ("delta", "dv01")]
        keys += [f"total.delta_usd_{when}", f"total.dv01_usd_{when}", f"hedge_units_{when}"]
    keys += list(M.PARTS)
    assert sorted(rec["answers"]) == sorted(rec["check"]) == sorted(keys)
    assert sorted(o["name"] for o in task["outputs"]) == sorted(keys)
    for name in keys:
        tol = Tolerance(**rec["tolerances"][name])
        a, b = rec["answers"][name], rec["check"][name]
        assert abs(a - b) <= tol.allowance(a, rec["units"][name]) / 10, (name, a, b)
    assert rec["tolerances"]["hedge_units_after"] == {"kind": "absolute", "value": 0.5}


# --- metric 4: both kits, offline, and option books untouched ---------------------------------

def test_option_books_unchanged_and_moves_regenerate(tmp_path, no_network):
    for kind, tasks, answers in (("options", BOOK_TASKS, BOOK_ANSWERS),
                                 ("options-moves", TASKS, ANSWERS)):
        out, ans = tmp_path / kind / "tasks", tmp_path / kind / "answers"
        generate.main(["practice", "--kind", kind, "--out", str(out), "--answers", str(ans)])
        for shipped, again in ((tasks, out), (answers, ans)):
            mine = sorted(p.relative_to(shipped) for p in shipped.rglob("*") if p.is_file())
            assert mine == sorted(p.relative_to(again) for p in again.rglob("*") if p.is_file())
            for rel in mine:
                if hashlib.sha256((shipped / rel).read_bytes()).digest() != \
                        hashlib.sha256((again / rel).read_bytes()).digest():
                    pytest.fail(f"{kind}: {rel} differs when regenerated", pytrace=False)


@pytest.mark.parametrize("kit", list(kits.KITS))
def test_moves_practice_runs_offline_in_both_kits(kit, tmp_path, monkeypatch, no_network):
    by_question = {t["question"]: tid for tid, t in TASK.items()}
    seen = {}

    def fake(adapter, prompt, track, workdir=None, **kw):
        tid = next(t for q, t in by_question.items() if q in prompt)
        task = TASK[tid]
        names = sorted(p.name for p in Path(workdir).iterdir())
        assert names == sorted(f["name"] for f in task["files"]), tid
        if not SPECS[tid].move.scenario:
            assert names == sorted([M.START_FILE, M.END_FILE])
        for f in task["files"]:
            data = (Path(workdir) / f["name"]).read_bytes()
            assert hashlib.sha256(data).hexdigest() == f["sha256"], (tid, f["name"])
        assert '"answer"' not in prompt and tid not in prompt, tid
        assert kits.get(kit).rule in prompt
        assert not any(json.dumps(v) in prompt for k, v in ANSWER[tid]["answers"].items()
                       if k.startswith("pnl_") and v), tid  # 0.0 is in the reply template
        seen[tid] = kw
        return _reply(ANSWER[tid]["answers"]), {}

    monkeypatch.setattr(adapters, "prepare", lambda adapter, k, track: {
        "ledger_models_version": None if k == kits.DEFAULT else kits.LEDGER_MODELS_MIN})
    monkeypatch.setattr(adapters, "run", fake)
    cli.main(["run", "--tasks", str(TASKS), "--adapter", "x:y", "--track", "analyst",
              "--kit", kit, "--out", str(tmp_path / "run")])
    summary = json.loads((tmp_path / "run" / "summary.json").read_text())
    assert summary["tasks"] == len(TASK) and summary["score"] == 100.0
    assert "by_tier" not in summary
    assert set(seen) == set(TASK) and all(kw["kit"] == kit for kw in seen.values())


# --- metric 5: the grader -----------------------------------------------------------------------

@pytest.mark.parametrize("tid", sorted(SPECS))
def test_truth_answers_score_full_marks(tid):
    for side in ("answers", "check"):
        res = grade(ANSWER[tid], _reply(ANSWER[tid][side]))
        assert res.parsed and res.score == 1.0, (tid, side)


@pytest.mark.parametrize("off", [101.0, -101.0])
@pytest.mark.parametrize("field", M.PARTS)
def test_grader_scores_moves(field, off):
    """A part off by $101 fails that field only; off by $99 it passes (owner, 25 Dec: an
    absolute $100)."""
    rec = ANSWER[ROLL]
    assert rec["tolerances"][field] == {"kind": "absolute", "value": 100.0}
    res = grade(rec, _reply({**rec["answers"], field: rec["answers"][field] + off}))
    assert [o.name for o in res.outputs if not o.correct] == [field]
    assert res.score == pytest.approx(1 - 1 / len(rec["answers"]))
    near = grade(rec, _reply({**rec["answers"], field: rec["answers"][field] + off * 99 / 101}))
    assert near.score == 1.0


def test_the_real_roll_figures():
    """The owner's figures for the real quarter roll (25 Dec, after VB-27's par curve fix)."""
    want = {"pnl_stock": -95126.24, "pnl_vol": 3649.04, "pnl_time": 44822.83,
            "pnl_rates": 3679.37, "pnl_total": -42975.00}
    for side in ("answers", "check"):
        for k, v in want.items():
            assert ANSWER[ROLL][side][k] == pytest.approx(v, abs=1.0), (side, k)


# --- metric 5 on the real roll: a plain tree's parts pass; the dividend in the wrong step fails --

def _plain_tree(opt, spot, vol, curve, divs, n):
    """A plain n-step CRR tree on escrowed dividends: no Black-Scholes last step, no smoothing,
    no extrapolation. A test's independent pricer, not the bench's."""
    T = inputs.year_frac(curve.val, opt.expiry)
    dt = T / n
    t = np.arange(n + 1) * dt
    df = curve.df(t)
    t_div = np.array([inputs.year_frac(curve.val, d.ex_date) for d in divs])
    pv0 = np.array([d.amount for d in divs]) * curve.df(t_div) if divs else np.zeros(0)
    s_star = spot - float(pv0.sum())
    pv_left = ((t_div[None, :] >= t[:, None] - 1e-12) * pv0[None, :]).sum(axis=1) / df
    u = math.exp(vol * math.sqrt(dt))
    disc = df[1:] / df[:-1]
    p = (1 / disc - 1 / u) / (u - 1 / u)
    sign = 1.0 if opt.right == "call" else -1.0

    def payoff(i):
        return sign * (s_star * u ** np.arange(-i, i + 1, 2, dtype=float) + pv_left[i] - opt.strike)

    v = np.maximum(payoff(n), 0.0)
    for i in range(n - 1, -1, -1):
        v = np.maximum(disc[i] * (p[i] * v[1:] + (1 - p[i]) * v[:-1]), payoff(i))
    return float(v[0])


def _plain(opt, spot, vol, curve, divs):
    return sum(_plain_tree(opt, spot, vol, curve, divs, n) for n in (500, 501)) / 2


def _plain_parts(books):
    """The ladder's parts priced by the plain tree, its own implied vols at both ends."""
    def vols(book):
        return [inputs.brent(lambda v, p=p: _plain(p.option, book.stocks[p.ticker].spot, v,
                                                   book.curve, book.option_dividends(p))
                             - p.market_price, *inputs.IV_BRACKET, xtol=1e-10)
                for p in book.positions]

    def value(book, vs):
        return M.book_value(book, vs, None, [
            _plain(p.option, book.stocks[p.ticker].spot, v, book.curve, book.option_dividends(p))
            for p, v in zip(book.positions, vs)])

    v0, v4 = vols(books[0]), vols(books[-1])
    return M.attribution(tuple(value(b, vs) for b, vs in zip(books, (v0, v0, v4, v4, v4))))


def _roll_books():
    spec = SPECS[ROLL]
    start = inputs.load_book(BOOKS.MARKET_DIR / f"{spec.book}.json")
    end = inputs.load_book(BOOKS.MARKET_DIR / f"{spec.move.to_extract}.json")
    return (start, *M.end_books(start, spec.move, end))


def _graded(parts):
    rec = ANSWER[ROLL]
    res = grade(rec, _reply({**rec["answers"], **{k: float(v) for k, v in parts.items()}}))
    return sorted(o.name for o in res.outputs if not o.correct)


def test_a_plain_500_501_step_tree_passes_on_the_real_roll():
    assert _graded(_plain_parts(_roll_books())) == []


def test_the_dividend_dropped_in_the_time_step_fails_on_the_real_roll():
    start, b1, _, b3, b4 = _roll_books()
    assert M.went_ex(start, b4.valuation_date)  # a dividend goes ex between the dates
    held = dataclasses.replace(b1, dividends=start.dividends)  # still in the schedule
    parts = _plain_parts((start, held, held, b3, b4))  # so it leaves in the time step
    assert parts["pnl_total"] == _plain_parts((start, b1, b1, b3, b4))["pnl_total"]
    assert _graded(parts) == ["pnl_stock", "pnl_time"]


@pytest.mark.parametrize("field", ["hedge_units_before", "hedge_units_after"])
def test_one_hedge_unit_off_fails(field):
    rec = ANSWER[LOT1]
    assert TASK[LOT1]["market"]["hedge"] == {"ticker": "AKAM", "lot_shares": 1}
    assert abs(rec["answers"][field]) > 1000  # thousands of shares: 1 unit is under 1e-3 of it
    res = grade(rec, _reply({**rec["answers"], field: rec["answers"][field] + 1}))
    assert [o.name for o in res.outputs if not o.correct] == [field]
    near = grade(rec, _reply({**rec["answers"], field: rec["answers"][field] + 0.4}))
    assert near.score == 1.0
    assert "unrounded" in TASK[LOT1]["question"] and "in lots of 1 share" in TASK[LOT1]["question"]


# --- guardrail: real quarter-end prices only ----------------------------------------------------

def test_roll_uses_real_quarter_end_inputs():
    spec = SPECS[ROLL]
    raw = json.loads((BOOKS.MARKET_DIR / f"{spec.move.to_extract}.json").read_text())
    closes = {r["ticker"]: float(r["price"]) for r in raw["rows"] if r["kind"] == "stock"}
    par = {r["tenor"]: float(r["par_yield_pct"]) for r in raw["rows"] if r["kind"] == "rate"}
    assert all("sec.gov" in r["source_url"] for r in raw["rows"] if r["kind"] == "stock")
    assert all("home.treasury.gov" in r["source_url"] for r in raw["rows"] if r["kind"] == "rate")
    value_usd = sum(float(r["value_usd"]) for r in raw["rows"] if r["kind"] == "option")
    for engine in ENGINES:
        ev = M.evaluate(spec, engine)
        end = ev.rungs[-1].book
        assert end.valuation_date.isoformat() == raw["priced_on"]
        assert {t: s.spot for t, s in end.stocks.items()} == closes
        assert {p.tenor: p.yield_pct for p in end.par_yields} == par
        shares = sum(s.shares * s.spot for s in end.stocks.values())
        assert ev.values[-1] - shares == pytest.approx(value_usd, abs=0.05), engine.NAME
    assert TASK[ROLL]["market"]["scenario"] is False
    assert all(TASK[t]["market"]["scenario"] is True for t in SPECS if t != ROLL)


def test_an_ineligible_roll_raises():
    # the December book has no next-quarter extract; the Zega book is another fund
    for to in ("zega-2026-10-31", "camelot-2025-09-30"):
        bad = M.Spec("bad", "camelot-2025-12-31", M.Move("quarter_roll", to), M.Hedge("CVX", 100))
        with pytest.raises(M.MoveError, match="not the next quarter end"):
            M.evaluate(bad, engine_crr)
    with pytest.raises(M.MoveError):
        M.Move("quarter_roll", "camelot-2025-12-31", stock_pct=Decimal(10))
    with pytest.raises(M.MoveError):
        M.Move("scenario")


# --- guardrail: one pricing path --------------------------------------------------------------

class FakeTruth:
    """A truth object with the engines' signatures and a toy price linear in vol (so its implied
    vol reprices exactly), counting every call."""

    NAME = "fake"

    def __init__(self):
        self.calls = {"price": 0, "greeks": 0, "implied_vol": 0}

    @staticmethod
    def _terms(opt, spot, curve, divs):
        t = inputs.year_frac(curve.val, opt.expiry)
        return 10 * float(curve.zero(t)) - sum(d.amount for d in divs), 0.4 * spot * t ** 0.5

    def price(self, opt, spot, vol, curve, divs):
        self.calls["price"] += 1
        a, b = self._terms(opt, spot, curve, divs)
        return a + b * vol

    def greeks(self, opt, spot, vol, curve, divs):
        self.calls["greeks"] += 1
        return Greeks(self.price(opt, spot, vol, curve, divs), 0.5, 0.01, 0.2, -0.03)

    def implied_vol(self, opt, spot, market_price, curve, divs):
        self.calls["implied_vol"] += 1
        a, b = self._terms(opt, spot, curve, divs)
        return (market_price - a) / b


def test_moves_never_price(monkeypatch):
    """With both engines and the European variant disabled, a task evaluates on the truth
    object it is given, and every rung value is that truth's price."""
    def refuse(*a, **k):
        raise AssertionError("priced outside the truth object")
    for mod in (engine_ql, engine_crr):
        for fn in ("price", "greeks", "implied_vol"):
            monkeypatch.setattr(mod, fn, refuse)
    for fn in ("price", "greeks", "implied_vol"):
        monkeypatch.setattr(BOOKS.European, fn, refuse)
    for tid in (ROLL, LOT1):
        fake = FakeTruth()
        ev = M.evaluate(SPECS[tid], fake)
        assert all(fake.calls.values()), fake.calls
        for r, v in zip(ev.rungs, ev.values):
            want = sum(fake.price(p.option, r.book.stocks[p.ticker].spot, vol, r.book.curve,
                                  r.book.option_dividends(p)) * p.multiplier * p.contracts
                       for p, vol in zip(r.book.positions, r.vols))
            assert v == pytest.approx(want + sum(s.shares * s.spot for s in r.book.stocks.values()))


# --- guardrail: practice only -----------------------------------------------------------------

def test_moves_are_practice_only():
    generate.v02_templates()  # loads every registered template
    assert M.NAME not in core.REGISTRY and M.NAME not in generate.v02_templates()
    shipped = {p.read_bytes() for p in BOOKS.MARKET_DIR.glob("*-*-*.json")}
    found = 0
    for path in sorted((ROOT / "tasks").glob("*/*.json")):
        task = json.loads(path.read_text())
        if task.get("template") != M.NAME:
            continue
        found += 1
        assert path.parent == TASKS and "tier" not in task
        for f in task["files"]:
            assert (path.parent / "files" / task["id"] / f["name"]).read_bytes() in shipped
    assert found == len(SPECS)
