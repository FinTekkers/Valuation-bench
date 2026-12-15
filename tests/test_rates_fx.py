import json
import math
from datetime import date
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from valuation_bench.core import REGISTRY, Tolerance, agree, generate
from valuation_bench.templates import rates_fx as rf

ROOT = Path(__file__).resolve().parent.parent
VALIDATOR = Draft202012Validator(json.loads((ROOT / "schema" / "task.schema.json").read_text()))
NAMES = sorted(n for n, t in REGISTRY.items() if t.area == "rates-fx")
D = date.fromisoformat


def test_area_has_templates_on_every_level():
    assert len(NAMES) == 9
    assert {REGISTRY[n].level for n in NAMES} == {1, 2, 3, 4}


@pytest.mark.parametrize("name", NAMES)
def test_instances_are_valid_checked_and_distinct(name):
    seen = set()
    for seed in (1, 2, 3):
        for idx in range(3):
            inst = generate(REGISTRY[name], seed, idx)
            agree(inst)
            task = inst.task_json(with_answers=True)
            errors = list(VALIDATOR.iter_errors(task))
            assert not errors, errors[0].message
            assert inst.area == "rates-fx" and inst.template == name
            assert all(o.name in inst.question for o in inst.outputs)
            seen.add(json.dumps([task["instrument"], task["market"]], sort_keys=True))
            for vname, alt in inst.variants.items():
                assert vname == vname.lower() and " " not in vname
                for o in inst.outputs:
                    if o.name not in alt:
                        continue
                    a, w = alt[o.name], inst.answers[o.name]
                    if isinstance(w, str):
                        assert a != w, vname
                    else:
                        assert not o.tolerance.ok(a, w, o.unit), (vname, o.name)
    assert len(seen) == 9  # distinct tasks per seed/idx


def test_generation_is_deterministic():
    for name in NAMES:
        a = generate(REGISTRY[name], 5, 0).answer_json()
        b = generate(REGISTRY[name], 5, 0).answer_json()
        assert a == b


# ------------------------------------------------------------ hand-anchored cases

MLK_2027 = {D("2027-01-18")}  # Martin Luther King Jr. Day, a US government securities holiday


def test_sofr_compound_over_a_holiday_weekend():
    # Hand-worked: Thu 14 Jan 2027 (1 day at 4.30%) and Fri 15 Jan (4 days to Tue 19 Jan over the
    # weekend and MLK Day, at 4.31%): [(1 + .0430/360)(1 + .0431*4/360) - 1] * 360/5.
    fix = {D("2027-01-14"): 4.30, D("2027-01-15"): 4.31}
    r = rf.sofr_compound(D("2027-01-14"), D("2027-01-19"), fix, MLK_2027)
    assert r == pytest.approx(4.30841184, abs=1e-8)
    q_rate, q_amt = rf._ql_sofr_coupon(D("2027-01-14"), D("2027-01-19"), fix, MLK_2027,
                                       1e8, 0, False)
    assert q_rate == pytest.approx(r, abs=1e-9)
    assert q_amt == pytest.approx(1e8 * r / 100 * 5 / 360, rel=1e-10)


def test_sofr_constant_rate_matches_daily_compounding_formula():
    # Daily compounding identity (ISDA/ARRC compounded-in-arrears formula): a constant rate r
    # over Mon 1 - Mon 8 Mar 2027 compounds to ((1 + r/360)^4 (1 + 3r/360) - 1) * 360/7.
    fix = {date(2027, 3, d): 5.0 for d in range(1, 6)}
    r = rf.sofr_compound(D("2027-03-01"), D("2027-03-08"), fix, set())
    want = ((1 + 0.05 / 360) ** 4 * (1 + 0.05 * 3 / 360) - 1) * 360 / 7 * 100
    assert r == pytest.approx(want, abs=1e-10)


def test_sofr_lookback_and_observation_shift_pick_the_right_fixings():
    # ARRC conventions, hand-worked with 2-day lookback over Thu 14 - Tue 19 Jan 2027:
    # lookback without shift: 14 Jan uses 12 Jan's SOFR for 1 day, 15 Jan uses 13 Jan's for 4
    # days, annualised over the 5-day interest period; observation shift: the observation period
    # is 12-14 Jan (1 day each), annualised over its own 2 days.
    fix = {D("2027-01-12"): 4.00, D("2027-01-13"): 4.10, D("2027-01-14"): 9.0, D("2027-01-15"): 9.0}
    lb = rf.sofr_compound(D("2027-01-14"), D("2027-01-19"), fix, MLK_2027, lookback=2)
    assert lb == pytest.approx(((1 + .04 / 360) * (1 + .041 * 4 / 360) - 1) * 360 / 5 * 100)
    sh = rf.sofr_compound(D("2027-01-14"), D("2027-01-19"), fix, MLK_2027, lookback=2, shift=True)
    assert sh == pytest.approx(((1 + .04 / 360) * (1 + .041 / 360) - 1) * 360 / 2 * 100)
    for shift, want in ((False, lb), (True, sh)):
        assert rf._ql_sofr_coupon(D("2027-01-14"), D("2027-01-19"), fix, MLK_2027, 1e6, 2,
                                  shift)[0] == pytest.approx(want, abs=1e-9)


def test_sofr_30d_average_start_on_a_weekend():
    # NY Fed SOFR Averages methodology: the 30-day average published Mon 1 Mar 2027 covers
    # Sat 30 Jan - Sun 28 Feb. 30 Jan is not a business day, so Fri 29 Jan's SOFR applies for
    # 30-31 Jan (2 days). Hand-derived run lengths (Presidents' Day 15 Feb 2027 is a holiday):
    runs = [2, 1, 1, 1, 1, 3, 1, 1, 1, 1, 4, 1, 1, 1, 3, 1, 1, 1, 1, 3]
    assert sum(runs) == 30
    hols = {D("2027-02-15")}
    fix = {D("2027-01-29"): 6.00}
    d = D("2027-02-01")
    while d < D("2027-03-01"):
        if d.weekday() < 5 and d not in hols:
            fix[d] = 5.00
        d = date.fromordinal(d.toordinal() + 1)
    prod = (1 + 0.06 * 2 / 360) * math.prod(1 + 0.05 * n / 360 for n in runs[1:])
    want = (prod - 1) * 360 / 30 * 100
    assert rf.sofr_average(D("2027-03-01"), 30, fix, hols) == pytest.approx(want, abs=1e-12)
    assert rf._sofr_average_fractions(D("2027-03-01"), 30, fix, hols) == pytest.approx(want,
                                                                                    abs=1e-12)


def test_bootstrap_reproduces_hull_table():
    # Hull, Options, Futures, and Other Derivatives, "Determining Treasury zero rates"
    # (bootstrap table): bills 0.25y @97.5, 0.5y @94.9, 1y @90.0; 1.5y 8% semiannual @96.0;
    # 2y 12% semiannual @101.6 give continuous zero rates 10.127, 10.469, 10.536, 10.681, 10.808.
    p = rf.bootstrap([(97.5, [(0.25, 100)]), (94.9, [(0.5, 100)]), (90.0, [(1.0, 100)]),
                      (96.0, [(0.5, 4), (1.0, 4), (1.5, 104)]),
                      (101.6, [(0.5, 6), (1.0, 6), (1.5, 6), (2.0, 106)])])
    zeros = [round(-math.log(df) / t * 100, 3) for t, df in p[1:]]
    assert zeros == [10.127, 10.469, 10.536, 10.681, 10.808]


def test_bootstrap_interpolates_log_linearly_between_pillars():
    p = rf.bootstrap([(1.0, [(1.0, 1.05)]), (1.0, [(2.0, 1.12)])])
    assert rf._loglinear(p, 1.5) == pytest.approx(math.sqrt(p[1][1] * p[2][1]))
    # a par swap whose middle cash flow falls between pillars is solved by bisection
    q = rf.bootstrap([(1.0, [(1.0, 1.04)]), (1.0, [(2.0, 0.05), (3.0, 1.05)])])
    pv = 0.05 * rf._loglinear(q, 2.0) + 1.05 * q[2][1]
    assert pv == pytest.approx(1.0, abs=1e-12)


def test_fx_cross_mid_hand_values():
    # Cross-rate arithmetic (hand-checked): multiply through USD, divide two XXX/USD or two
    # USD/XXX quotes.
    q = {"EUR/USD": 1.1000, "GBP/USD": 1.2500, "USD/JPY": 150.00, "USD/CAD": 1.2500}
    assert rf.cross_mid("EUR", "JPY", q) == pytest.approx(165.00)
    assert rf.cross_mid("EUR", "GBP", q) == pytest.approx(0.88)
    assert rf.cross_mid("CAD", "JPY", q) == pytest.approx(120.00)
    assert rf._pair("JPY", "EUR") == ("EUR", "JPY") and rf._pair("CHF", "CAD") == ("CAD", "CHF")


def test_fx_cross_bid_ask_hand_values():
    # Textbook two-way cross rules: EUR/JPY bid = EURUSD bid x USDJPY bid;
    # EUR/GBP bid = EURUSD bid / GBPUSD ask; CAD/JPY bid = USDJPY bid / USDCAD ask.
    q = {"EUR/USD": (1.1050, 1.1052), "USD/JPY": (150.10, 150.12),
         "GBP/USD": (1.2500, 1.2502), "USD/CAD": (1.3500, 1.3503)}
    assert rf.cross_bid_ask("EUR", "JPY", q) == pytest.approx((165.86050, 165.912624))
    assert rf.cross_bid_ask("EUR", "GBP", q) == pytest.approx((1.1050 / 1.2502, 1.1052 / 1.2500))
    assert rf.cross_bid_ask("CAD", "JPY", q) == pytest.approx((150.10 / 1.3503, 150.12 / 1.3500))
    # spread in JPY pips (0.01): (165.912624 - 165.8605) / 0.01
    bid, ask = rf.cross_bid_ask("EUR", "JPY", q)
    assert (ask - bid) / rf._pip("EUR", "JPY") == pytest.approx(5.2124)


def test_fx_forward_covered_interest_parity():
    # Hand-worked CIP: EUR/USD 1.1000, USD 5% ACT/360, EUR 3% ACT/360, 90 days
    # F = 1.1 x 1.0125 / 1.0075 = 1.105459057...; points = +54.59 pips.
    f = rf.fx_forward(1.1, 3.0, 5.0, 90, 360, 360)
    assert f == pytest.approx(1.1 * 1.0125 / 1.0075) and f == pytest.approx(1.1054590571, abs=1e-10)
    assert (f - 1.1) / 0.0001 == pytest.approx(54.590571, abs=1e-5)
    # GBP is ACT/365: GBP/USD 1.2500, GBP 4% (365), USD 5% (360), 182 days
    g = rf.fx_forward(1.25, 4.0, 5.0, 182, 365, 360)
    assert g == pytest.approx(1.25 * (1 + 0.05 * 182 / 360) / (1 + 0.04 * 182 / 365))


def test_fx_spot_dates_around_holidays():
    # Market convention: a USD holiday on T+1 does not delay spot for a USD pair; spot itself
    # must be good in both centres; USD/CAD is T+1; crosses must not settle on a USD holiday.
    july4 = {"USD": {D("2025-07-04")}, "EUR": set(), "JPY": set(), "CAD": {D("2025-07-01")},
             "GBP": set()}
    assert rf.spot_date("EUR", "USD", D("2025-07-03"), july4) == D("2025-07-07")
    assert rf.spot_date("EUR", "USD", D("2025-07-03"), july4, usd_counts_t1=True) == D("2025-07-08")
    assert rf.spot_date("USD", "JPY", D("2025-07-02"), july4) == D("2025-07-07")
    assert rf.spot_date("USD", "CAD", D("2025-06-30"), july4) == D("2025-07-02")
    assert rf.spot_date("USD", "CAD", D("2025-06-30"), july4, cad_t1=False) == D("2025-07-03")
    thanks = {"USD": {D("2025-11-27")}, "EUR": set(), "GBP": set()}
    assert rf.spot_date("EUR", "GBP", D("2025-11-25"), thanks) == D("2025-11-28")
    assert rf.spot_date("EUR", "GBP", D("2025-11-25"), thanks, usd_final=False) == D("2025-11-27")
    for base, quote, trade, hols in (("EUR", "USD", "2025-07-03", july4),
                                     ("USD", "CAD", "2025-06-30", july4),
                                     ("EUR", "GBP", "2025-11-25", thanks)):
        h = {c: sorted(v) for c, v in hols.items()}
        assert rf._ql_spot_date(base, quote, D(trade), h) == rf.spot_date(base, quote, D(trade),
                                                                          hols)


def test_messy_quotes_pick_latest_firm_fresh_row():
    csv = ("time_utc,pair,bid,ask,status\n"
           "10:00:00.000,EUR/USD,1.10000,1.10020,FIRM\n"      # stale
           "10:00:50.000,eurusd,1.10100,1.10120,FIRM\n"       # the one
           "10:00:55.000,EUR-USD,1.20000,1.20020,INDIC\n"     # indicative
           "10:01:05.000,EUR USD,1.30000,1.30020,FIRM\n")     # after the as-of
    rows = rf._parse_csv(csv)
    mids = rf.latest_mids(rows, 10 * 3600 + 60, 30)
    assert mids == {"EUR/USD": pytest.approx(1.1011)}


def test_prune_drops_variants_within_tolerance():
    out = [rf.Output("x", "%", Tolerance("bp", 0.5))]
    assert rf._prune(out, {"x": 5.0}, {"same": {"x": 5.001}, "far": {"x": 5.01}}) == {
        "far": {"x": 5.01}}
