import datetime as dt
import json
import random
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from valuation_bench import core
from valuation_bench.prompt import render
from valuation_bench.templates import equities as eq

ROOT = Path(__file__).resolve().parent.parent
VALIDATOR = Draft202012Validator(json.loads((ROOT / "schema" / "task.schema.json").read_text()))
TEMPLATES = sorted(n for n, t in core.REGISTRY.items() if t.area == "equities")


def test_area_has_templates_at_every_level():
    assert 6 <= len(TEMPLATES) <= 9
    assert {core.REGISTRY[n].level for n in TEMPLATES} == {1, 2, 3, 4}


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
            seen.add(json.dumps(task["market"], sort_keys=True))
    assert len(seen) == 9  # distinct tasks per seed/idx
    again = core.generate(t, 1, 0)
    assert again.answers == core.generate(t, 1, 0).answers


@pytest.mark.parametrize("name", TEMPLATES)
def test_first_draws_agree_without_retries(name):
    t = core.REGISTRY[name]
    for i in range(20):
        core.agree(t.build(random.Random(f"agree|{i}"), f"x-{i}"))


def test_common_variants_show_up():
    names = set()
    for n in TEMPLATES:
        for i in range(4):
            names |= set(core.generate(core.REGISTRY[n], 5, i).variants)
    assert {"price-return-only", "dividend-on-pay-date", "forgot-split", "wrong-quantile-index",
            "linking-error"} <= names


# ---- hand anchors

def test_total_return_anchor():
    # S&P DJI "Index Mathematics Methodology": total return index TR_t = TR_{t-1} (P_t + D_t)/P_{t-1}.
    # 100 -> ex-date close 98 with a 2.00 dividend -> 105: TR = (1 + 2/98) * 1.05 - 1 = 7.142857%.
    d = [dt.date(2025, 3, 3), dt.date(2025, 3, 4), dt.date(2025, 3, 5)]
    closes = dict(zip(d, [100.0, 98.0, 105.0]))
    divs = [(d[1], 2.0)]
    want = (1 + 2 / 98) * 1.05 - 1
    assert eq._tr_shares(closes, divs, d[0], d[2]) == pytest.approx(want, abs=1e-12)
    assert eq._tr_index(closes, divs, d[0], d[2]) == pytest.approx(want, abs=1e-12)


def test_split_adjustment_anchor_aapl_2020():
    # Apple's 4-for-1 split, ex-date 31 Aug 2020; raw close on 28 Aug 2020 was 499.23, which data
    # vendors show split-adjusted as 124.8075.
    closes = [499.23, 129.04]
    f = eq.crsp_factor(closes, [("split", 1, 4.0)], 0)
    assert f == 0.25 and closes[0] * f == pytest.approx(124.8075)
    # CRSP-style dividend factor: 0.82 on a prior close of 455.61 -> 1 - 0.82/455.61
    f = eq.crsp_factor([455.61, 444.45], [("dividend", 1, 0.82)], 0)
    assert f == pytest.approx(1 - 0.82 / 455.61)


def test_xirr_anchor_excel():
    # Microsoft Excel XIRR documentation example: result 0.373362535.
    flows = [(dt.date(2008, 1, 1), -10000), (dt.date(2008, 3, 1), 2750),
             (dt.date(2008, 10, 30), 4250), (dt.date(2009, 2, 15), 3250),
             (dt.date(2009, 4, 1), 2750)]
    assert eq.xirr_newton(flows) == pytest.approx(0.373362535, abs=1e-8)
    assert eq.xirr_bisect(flows) == pytest.approx(0.373362535, abs=1e-8)


def test_historical_var_anchor_hull():
    # Hull (Options, Futures, and Other Derivatives, historical simulation): with 500 scenarios
    # the one-day 99% VaR is the 5th-worst loss.
    losses = [float(x) for x in range(1, 501)]
    var, es = eq.hist_var_es(losses, 5)
    assert var == 496.0 and es == 498.0
    assert eq._var_by_count(losses, 5) == 496.0


def test_parametric_var_anchor_hull():
    # Hull, model-building approach: $10m Microsoft, daily vol 2% -> 10-day 99% VaR ~ $1,471,300;
    # adding $5m AT&T (daily vol 1%, correlation 0.3) -> 10-day 99% VaR ~ $1,620,100.
    z = eq.Z[0.99]
    assert eq.param_var([10e6], [0.02], [[1.0]], z, 10) == pytest.approx(1_471_300, rel=2e-4)
    corr = [[1.0, 0.3], [0.3, 1.0]]
    assert eq.param_var([10e6, 5e6], [0.02, 0.01], corr, z, 10) == pytest.approx(1_620_100, rel=2e-4)
    assert eq.param_var_cholesky([10e6, 5e6], [0.02, 0.01], corr, z, 10) == pytest.approx(
        1_620_100, rel=2e-4)


def test_etf_look_through_hand_case():
    # Hand case: 1m direct, 2m ETF A (5% XYZ), 4m ETF B (2% XYZ, 25% ETF A), 3m other:
    # 1m + 2m*5% + 4m*(2% + 25%*5%) = 1.23m of 10m = 12.3%.
    inst = core.generate(core.REGISTRY["equities.etf-look-through"], 1, 0)
    h = {x["name"]: x["market_value"] for x in inst.instrument["holdings"]}
    w = inst.market["etf_holdings_weights"]
    want = (h["XYZ common stock"] + h["ETF A"] * w["ETF A"]["XYZ common stock"]
            + h["ETF B"] * (w["ETF B"]["XYZ common stock"]
                            + w["ETF B"]["ETF A"] * w["ETF A"]["XYZ common stock"]))
    assert inst.answers["exposure_usd"] == pytest.approx(want)
    assert 1e6 + 2e6 * 0.05 + 4e6 * (0.02 + 0.25 * 0.05) == pytest.approx(1.23e6)


def test_messy_table_is_messy():
    for i in range(5):
        inst = core.generate(core.REGISTRY["equities.messy-total-return"], 3, i)
        rows = inst.market["vendor_extract"]["rows"]
        dates = [r.split("|")[0] for r in rows]
        assert dates != sorted(dates) and len(dates) == len(set(dates)) + 1
        d = sorted({dt.date.fromisoformat(x) for x in dates})
        weekdays = sum(1 for k in range((d[-1] - d[0]).days + 1)
                       if (d[0] + dt.timedelta(days=k)).weekday() < 5)
        assert weekdays == len(d) + 1  # exactly one missing trading day
