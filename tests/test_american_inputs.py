"""American option book inputs: the zero curve, day count, dividend rule, book loading and the
guardrail scans. No engine runs here, so these are fast."""
import ast
import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
import QuantLib as ql

from valuation_bench.american import inputs
from valuation_bench.american.inputs import (
    Dividend,
    ParYield,
    bootstrap_par,
    dividends_in_life,
    load_book,
    par_bond_price,
    pillar_date,
    year_frac,
)

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "src/valuation_bench/american"
FIXTURE = ROOT / "tests/fixtures/american/synthetic_practice_book.json"
REAL_BOOKS = sorted((ROOT / "src/valuation_bench/data/market").glob("*-*-*.json"))
BOOKS = [FIXTURE, *REAL_BOOKS]


def test_real_practice_books_are_found():
    assert len(REAL_BOOKS) >= 3, REAL_BOOKS


# --- metric 5: the zero curve reprices every par yield ------------------------------------

@pytest.mark.parametrize("path", BOOKS, ids=lambda p: p.stem)
def test_zero_curve_reprices_par_yields(path):
    book = load_book(path)
    assert len(book.par_yields) >= 10
    for p in book.par_yields:
        assert abs(par_bond_price(book.curve, book.valuation_date, p) - 1) < 1e-8, p


FULL_TENORS = ["1 Mo", "2 Mo", "3 Mo", "4 Mo", "6 Mo", "1 Yr", "2 Yr", "3 Yr", "5 Yr", "7 Yr",
               "10 Yr", "20 Yr", "30 Yr"]


@pytest.mark.parametrize("val", [date(2027, 3, 15), date(2027, 1, 31), date(2028, 8, 31)])
def test_zero_curve_reprices_full_inverted_tenor_set(val):
    """1 to 360 months, inverted (5.6% short to 3.2% long): single-flow bills up to 6 months,
    semiannual bonds with a short first period beyond, month-end clamped pillars."""
    par = [ParYield(t, pillar_date(val, t), 5.6 - 0.2 * i) for i, t in enumerate(FULL_TENORS)]
    curve = bootstrap_par(val, par)
    assert curve.dates[0] == val and curve.rates[0] == curve.rates[1]  # flat t=0 node
    assert curve.rates[1] > curve.rates[-1]  # inverted
    for p in par:
        assert abs(par_bond_price(curve, val, p) - 1) < 1e-8, p


def test_first_coupon_period_rolls_back_from_the_pillar():
    """31 Dec valuation, 1 Yr pillar 31 Dec: the first coupon (30 Jun) starts on 31 Dec, not on
    30 Dec (six months before 30 Jun), so it is a full coupon."""
    val = date(2025, 12, 31)
    p = ParYield("1 Yr", pillar_date(val, "1 Yr"), 3.5)
    assert inputs.par_flows(val, p) == [(date(2026, 6, 30), 0.0175), (date(2026, 12, 31), 1.0175)]


@pytest.mark.parametrize("name, want", [
    ("camelot-2025-12-31", {"1 Yr": 3.4494, "2 Yr": 3.4398}),
    ("camelot-2025-09-30", {"1 Yr": 3.6455, "2 Yr": 3.5660}),  # unchanged by the coupon date fix
])
def test_practice_book_zero_rates(name, want):
    book = load_book(ROOT / "src/valuation_bench/data/market" / f"{name}.json")
    zero = dict(zip(book.curve.dates, book.curve.rates))
    pillars = {p.tenor: p.pillar for p in book.par_yields}
    for tenor, pct in want.items():
        assert zero[pillars[tenor]] * 100 == pytest.approx(pct, abs=2e-4), tenor


def test_zero_curve_shift_moves_every_node_including_t0():
    curve = load_book(FIXTURE).curve
    up = curve.shifted(inputs.DV01_SHIFT)
    assert up.dates == curve.dates
    assert all(b - a == pytest.approx(1e-4, abs=1e-15) for a, b in zip(curve.rates, up.rates))


# --- day count and dividend dates -----------------------------------------------------------

@pytest.mark.parametrize("path", BOOKS, ids=lambda p: p.stem)
def test_day_count_is_actual_365_fixed_for_expiry_and_ex_dates(path):
    assert inputs.DAY_COUNT == "Actual/365 Fixed"
    dc = ql.Actual365Fixed()
    book = load_book(path)
    v = book.valuation_date
    qd = lambda d: ql.Date(d.day, d.month, d.year)
    dates = [p.option.expiry for p in book.positions]
    dates += [d.ex_date for ds in book.dividends.values() for d in ds]
    assert dates
    for d in dates:
        assert year_frac(v, d) == pytest.approx(dc.yearFraction(qd(v), qd(d)), abs=1e-15)


def test_dividend_rule_boundaries():
    val, expiry = date(2031, 3, 14), date(2031, 12, 19)
    on_val = Dividend(val, 1.0)
    inside = Dividend(date(2031, 6, 20), 1.0)
    on_expiry = Dividend(expiry, 1.0)
    after = Dividend(date(2031, 12, 20), 1.0)
    got = dividends_in_life(val, expiry, [after, on_expiry, inside, on_val])
    # an ex-date on the valuation date is already out of the spot; one on expiry is still in
    # the escrow (cum at that instant); one after expiry never matters
    assert got == [inside, on_expiry]


def test_book_option_dividends_follow_the_rule():
    book = load_book(FIXTURE)
    call = next(p for p in book.positions if p.ticker == "SYN-A" and p.option.right == "call")
    ex = [d.ex_date for d in book.option_dividends(call)]
    assert ex == [date(2031, 5, 16), date(2031, 8, 15), date(2031, 12, 19)]


# --- load-time rejections -------------------------------------------------------------------

def _edited_fixture(tmp_path, edit) -> Path:
    data = json.loads(FIXTURE.read_text())
    edit(data)
    p = tmp_path / "book.json"
    p.write_text(json.dumps(data))
    return p


def test_load_book_rejects_expiry_beyond_last_pillar(tmp_path):
    def edit(d):
        next(r for r in d["rows"] if r["kind"] == "option")["expiry"] = "2062-01-20"
    with pytest.raises(ValueError, match="last curve pillar"):
        load_book(_edited_fixture(tmp_path, edit))


def test_load_book_rejects_european_option(tmp_path):
    def edit(d):
        next(r for r in d["rows"] if r["kind"] == "option")["exercise_style"] = "European"
    with pytest.raises(ValueError, match="only American"):
        load_book(_edited_fixture(tmp_path, edit))


def test_load_book_market_price_and_shares():
    book = load_book(FIXTURE)
    call = next(p for p in book.positions if p.ticker == "SYN-A" and p.option.right == "call")
    assert call.market_price == pytest.approx(26780.00 / (20 * 100))
    assert book.stocks["SYN-A"].shares == 2000  # held by the book's fund
    assert book.stocks["SYN-B"].shares == 0  # held by another fund: spot only


# --- guardrail 1: the CRR side imports nothing from QuantLib ---------------------------------

def _imports(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
        elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "__import__":
            names |= {a.value for a in node.args if isinstance(a, ast.Constant)}
    return names


@pytest.mark.parametrize("name", ["inputs.py", "engine_crr.py"])
def test_crr_side_has_no_quantlib_import(name):
    names = _imports(PKG / name)
    assert not any(n.split(".")[0].lower() == "quantlib" for n in names), names
    assert "valuation_bench.american.engine_ql" not in names


def test_crr_prices_with_quantlib_blocked():
    code = """
import sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] == "QuantLib":
            raise ImportError("QuantLib is blocked")
sys.meta_path.insert(0, Block())
from datetime import date
from valuation_bench.american import engine_crr
from valuation_bench.american.inputs import OptionSpec, ZeroCurve
v = date(2024, 1, 2)
print(engine_crr.price(OptionSpec("put", 40.0, date(2024, 7, 2)), 40.0, 0.2,
                       ZeroCurve.flat(v, 0.0488, date(2024, 7, 2)), []))
assert "QuantLib" not in sys.modules
"""
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         timeout=120, check=False)
    assert out.returncode == 0, out.stderr
    assert 1.5 < float(out.stdout) < 2.5


# --- guardrail 3: units are defined once, in inputs ------------------------------------------

UNIT_VALUES = {inputs.DV01_SHIFT, inputs.VOL_POINT, inputs.VEGA_H, inputs.DOLLAR_GAMMA_MOVE}


@pytest.mark.parametrize("name", ["book.py", "engine_crr.py", "engine_ql.py"])
def test_units_and_bumps_come_from_inputs(name):
    tree = ast.parse((PKG / name).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant):
            v = node.value
            if isinstance(v, float):
                assert v not in UNIT_VALUES, f"{name}:{node.lineno} repeats unit literal {v}"
            if isinstance(v, str):
                assert "USD" not in v and "vol point" not in v, f"{name}:{node.lineno}"


def test_units_cover_every_result_field():
    from valuation_bench.american.book import PositionResult
    fields = set(PositionResult.__dataclass_fields__) - {"id", "ticker"}
    assert set(inputs.UNITS) == fields == set(inputs.TOLERANCES)
    assert set(inputs.TOTAL_TOLERANCES) <= fields


# --- guardrail 4: no scored task, fund or book --------------------------------------------

def test_no_american_template_is_registered():
    from valuation_bench import templates
    assert not any("american" in m for m in templates.MODULES)


def test_fixture_is_synthetic():
    data = json.loads(FIXTURE.read_text())
    tickers = {r["ticker"] for r in data["rows"] if "ticker" in r}
    assert tickers and all(t.startswith("SYN-") for t in tickers)
    assert data["fund"]["name"].startswith("Synthetic")
