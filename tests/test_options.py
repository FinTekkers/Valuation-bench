import datetime as dt
import json
import math
import random
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from valuation_bench import core
from valuation_bench.prompt import render
from valuation_bench.templates import options as op

ROOT = Path(__file__).resolve().parent.parent
VALIDATOR = Draft202012Validator(json.loads((ROOT / "schema" / "task.schema.json").read_text()))
TEMPLATES = sorted(n for n, t in core.REGISTRY.items() if t.area == "options")


def test_area_has_templates_at_levels_1_to_3():
    assert 6 <= len(TEMPLATES) <= 9
    assert {core.REGISTRY[n].level for n in TEMPLATES} == {1, 2, 3}


@pytest.mark.parametrize("name", TEMPLATES)
def test_generated_tasks_are_valid_agree_and_variants_differ(name):
    t = core.REGISTRY[name]
    seen = set()
    for seed in (1, 2, 3):
        for idx in range(3):
            inst = core.generate(t, seed, idx)
            task = inst.task_json(with_answers=True)
            errors = list(VALIDATOR.iter_errors(task))
            assert not errors, errors[0].message
            core.agree(inst)
            outs = {o.name: o for o in inst.outputs}
            assert set(inst.answers) == set(outs) == set(inst.check)
            for vname, vals in inst.variants.items():
                assert vname == vname.lower() and " " not in vname
                for k, v in vals.items():
                    o = outs[k]
                    assert abs(v - inst.answers[k]) > o.tolerance.allowance(inst.answers[k], o.unit)
            assert inst.question in render(task, "closed-book")
            seen.add(json.dumps([task["instrument"], task["market"]], sort_keys=True))
    assert len(seen) == 9


@pytest.mark.parametrize("name", TEMPLATES)
def test_first_draws_agree_without_retries(name):
    # the two methods must genuinely agree, not just eventually via rejection sampling
    t = core.REGISTRY[name]
    for i in range(20):
        core.agree(t.build(random.Random(f"agree|{i}"), f"x-{i}"))


def test_common_variants_show_up():
    names = set()
    for n in TEMPLATES:
        names |= set(core.generate(core.REGISTRY[n], 5, 0).variants)
    assert {"no-dividend-adjustment", "vega-per-1.00", "theta-per-year", "rate-not-converted",
            "call-put-swap"} <= names


# ---- Hull anchors (Options, Futures, and Other Derivatives)

def test_hull_bsm_example_42_40():
    # Hull Example 15.6: S=42, K=40, r=10%, sigma=20%, T=0.5 -> call 4.76, put 0.81.
    a = {"S": 42.0, "K": 40.0, "T": 0.5, "r": 0.10, "q": 0.0, "vol": 0.20}
    assert round(op.bsm_price(**a, cp="call"), 2) == 4.76
    assert round(op.bsm_price(**a, cp="put"), 2) == 0.81
    assert round(op.ql_black(42, 40, 0.5, 0.10, 0.0, 0.20, "call").value(), 2) == 4.76
    assert round(op.ql_black(42, 40, 0.5, 0.10, 0.0, 0.20, "put").value(), 2) == 0.81


def test_hull_index_option_with_dividend_yield():
    # Hull Example 17.1: index 930, K=900, r=8%, q=3%, sigma=20%, T=2/12 -> call 51.83.
    assert round(op.bsm_price(930, 900, 2 / 12, 0.08, 0.03, 0.20, "call"), 2) == 51.83
    assert round(op.ql_black(930, 900, 2 / 12, 0.08, 0.03, 0.20, "call").value(), 2) == 51.83


def test_hull_greeks_example():
    # Hull Ch. 19 running example: S=49, K=50, r=5%, sigma=20%, T=20 weeks (0.3846):
    # price 2.40, delta 0.522, gamma 0.066, vega 12.1 (per 1.00), theta -4.31 per year, rho 8.91.
    g = op.bsm_greeks(49, 50, 0.3846, 0.05, 0.0, 0.20, "call")
    assert round(op.bsm_price(49, 50, 0.3846, 0.05, 0.0, 0.20, "call"), 2) == 2.40
    assert round(g["delta"], 3) == 0.522 and round(g["gamma"], 3) == 0.066
    assert round(g["vega"], 1) == 12.1 and round(g["theta"], 2) == -4.31 and round(g["rho"], 2) == 8.91
    q = op._quoted(g)  # quoting units used by the bench
    assert q["vega"] == pytest.approx(0.121, abs=5e-4) and q["theta"] == pytest.approx(-4.31 / 365, rel=2e-3)


def test_hull_implied_vol_example():
    # Hull Section 15.11: call 1.875, S=21, K=20, r=10%, T=0.25 -> implied vol 23.5%.
    iv = op.implied_vol_newton(1.875, 21, 20, 0.25, 0.10, 0.0, "call")
    assert round(iv, 3) == 0.235
    val = dt.date(2025, 1, 1)
    opt, proc = op.ql_option(21, 20, val, val + dt.timedelta(days=365), 0.10, 0.0, 0.2, "call")
    # one-year QuantLib version of the same problem agrees with our Newton solver
    p1 = op.bsm_price(21, 20, 1.0, 0.10, 0.0, 0.30, "call")
    assert opt.impliedVolatility(p1, proc, 1e-10, 1000, 1e-4, 5.0) == pytest.approx(
        op.implied_vol_newton(p1, 21, 20, 1.0, 0.10, 0.0, "call"), abs=1e-8)


def test_hull_put_call_parity_example():
    # Hull Section 11.4: S=31, K=30, r=10%, T=0.25, c=3, p=2.25: p + S exceeds c + K e^{-rT} by 0.99.
    assert round(op.parity_residual(3.0, 2.25, 31, 30, 0.25, 0.10, 0.0), 2) == -0.99


def test_straddle_and_spread_from_hull_prices():
    # From Hull Example 15.6 prices: straddle at 40 = 4.76 + 0.81 = 5.57 (rounded legs).
    a = {"S": 42.0, "T": 0.5, "r": 0.10, "q": 0.0, "vol": 0.20}
    straddle = op.bsm_price(K=40, cp="call", **a) + op.bsm_price(K=40, cp="put", **a)
    assert round(straddle, 2) == 5.57
    # vertical spread value is bounded by the discounted strike gap
    spread = op.bsm_price(K=40, cp="call", **a) - op.bsm_price(K=45, cp="call", **a)
    assert 0 < spread < 5 * math.exp(-0.05)


def test_money_market_conversion():
    # Hull Ch. 4 rate conversion: 5% simple ACT/360 for 90 days is a growth factor 1.0125, so the
    # continuous ACT/365 rate is ln(1.0125) / (90/365) = 5.0380%.
    assert op.mm_to_continuous(0.05, 90) == pytest.approx(math.log(1.0125) * 365 / 90, abs=1e-15)
    assert round(100 * op.mm_to_continuous(0.05, 90), 4) == 5.0380
