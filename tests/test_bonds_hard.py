"""Hard (v0.2) bond templates: schema, two-way agreement, distinct variants, unstated
conventions and hand anchors.

valuation-service replies are replayed from tests/fixtures/fintekkers.json, so these tests
run offline. To refresh the fixtures after a template change:

    VB_FINTEKKERS=record .venv/bin/python -m pytest tests/test_bonds_hard.py
"""
import json
import os
import re
from datetime import date, timedelta
from pathlib import Path

import pytest
import QuantLib as ql
from jsonschema import Draft202012Validator

from valuation_bench import fintekkers as fk
from valuation_bench.core import REGISTRY, agree, generate
from valuation_bench.templates import bonds as B
from valuation_bench.templates import bonds_hard as H

ROOT = Path(__file__).resolve().parent.parent
VALIDATOR = Draft202012Validator(json.loads((ROOT / "schema" / "task.schema.json").read_text()))
TEMPLATES = sorted(n for n in REGISTRY if n.startswith("bonds.") and n.endswith("-hard"))
SEED, PER_TEMPLATE = 1, 4
USES_SERVICE = {"bonds.tbill-investment-rate-hard", "bonds.frn-payment-hard", "bonds.tips-deflation-hard",
                "bonds.callable-negative-ytw-hard"}


@pytest.fixture(autouse=True)
def _replay(monkeypatch):
    if os.environ.get("VB_FINTEKKERS") != "record":
        monkeypatch.setenv("VB_FINTEKKERS", "replay")


def test_six_hard_templates_registered():
    assert len(TEMPLATES) == 6
    assert "bonds.treasury-term-sheet-hard" in TEMPLATES
    assert all(REGISTRY[n].area == "bonds" for n in TEMPLATES)


@pytest.mark.parametrize("name", TEMPLATES)
def test_instances_are_valid_and_checked(name):
    ids, firsts = set(), set()
    for i in range(PER_TEMPLATE):
        inst = generate(REGISTRY[name], SEED, i)
        agree(inst)
        for with_answers in (True, False):
            errors = list(VALIDATOR.iter_errors(inst.task_json(with_answers)))
            assert not errors, errors[0].message
            assert "level" not in inst.task_json(with_answers)
        assert inst.sources and inst.question
        assert set(inst.answers) == {o.name for o in inst.outputs} == set(inst.check)
        tol = {o.name: o for o in inst.outputs}
        assert inst.variants, f"{inst.id}: no convention variants"
        for vname, alt in inst.variants.items():
            assert re.fullmatch(r"[a-z0-9]+(-[a-zA-Z0-9+]+)*", vname), vname
            for k, v in alt.items():
                a = inst.answers[k]
                if isinstance(a, str):
                    assert v != a
                else:
                    assert abs(v - a) > tol[k].tolerance.allowance(a, tol[k].unit), (vname, k)
        ids.add(inst.id)
        firsts.add(json.dumps(inst.answers, sort_keys=True))
    assert len(ids) == len(firsts) == PER_TEMPLATE


@pytest.mark.parametrize("name", TEMPLATES)
def test_generation_is_deterministic(name):
    a, b = generate(REGISTRY[name], SEED, 0), generate(REGISTRY[name], SEED, 0)
    assert a.task_json(True) == b.task_json(True)


# what a v0.2 task must leave for the model to know
STATED = re.compile(r"act/act|actual/|30/360|/360|/365|day.?count|t\+[0-9]|lockout|holiday|interpolat|"
                    r"\bfloor|end.of.month|money.market|quadratic|\blag\b|rounded", re.IGNORECASE)


@pytest.mark.parametrize("name", TEMPLATES)
def test_conventions_are_not_stated(name):
    for i in range(PER_TEMPLATE):
        t = generate(REGISTRY[name], SEED, i).task_json(False)
        text = json.dumps({k: t[k] for k in ("instrument", "market", "question", "outputs")})
        assert not STATED.search(text), (name, STATED.search(text).group(0))


def test_answers_cite_the_valuation_service_where_it_is_right():
    for name in TEMPLATES:
        answers_src = generate(REGISTRY[name], SEED, 0).sources[0]
        assert (fk.SERVICE in answers_src) == (name in USES_SERVICE), name


def test_draws_hit_the_hard_cases():
    # the hard part must actually be exercised across a seed's instances
    bills = [generate(REGISTRY["bonds.tbill-investment-rate-hard"], SEED, i) for i in range(8)]
    assert any("year-365-always" in b.variants for b in bills)  # a 29-February year
    tips = [generate(REGISTRY["bonds.tips-deflation-hard"], SEED, i) for i in range(PER_TEMPLATE)]
    for t in tips:
        assert t.answers["index_ratio"] < 1
        assert t.answers["principal_at_maturity"] == t.market["face_amount_usd"]  # floored at par
        assert t.answers["final_coupon_amount"] < t.market["face_amount_usd"] * t.instrument["coupon_rate_pct"] / 200
    for i in range(PER_TEMPLATE):
        c = generate(REGISTRY["bonds.callable-negative-ytw-hard"], SEED, i)
        assert c.answers["yield_to_worst"] < -10 < 0 < c.answers["yield_to_maturity"]
    frns = [generate(REGISTRY["bonds.frn-payment-hard"], SEED, i) for i in range(8)]
    assert any("no-lockout" in f.variants for f in frns)
    assert any("no-zero-floor" in f.variants for f in frns)


# ------------------------------------------------------------------ hand anchors: T-bills

def test_tbill_cfr_52_week_example():
    # 31 CFR 356 Appendix B VI.D: 52-week bill issued 7 Jun 1990, due 6 Jun 1991, price 92.265000
    # (discount rate 7.65%), r = 364, y = 365 -> investment rate 8.237%.
    assert H.bill_price(7.65, 364) == 92.265
    assert round(H.investment_rate(92.265, 364, 365) * 100, 3) == 8.237
    assert round(H.investment_rate_bisect(92.265, 364, 365) * 100, 3) == 8.237


@pytest.mark.parametrize("cusip, issue, maturity, high_rate, price, published", [
    # TreasuryDirect auction results (also valuation-service VS-202 golden cases)
    ("912797FS1", date(2023, 6, 15), date(2024, 6, 13), 4.930, 95.015222, 5.208),  # y = 366
    ("912797WJ2", date(2026, 10, 1), date(2027, 9, 30), 4.400, 95.551111, 4.616),
    ("912797WA1", date(2026, 9, 3), date(2027, 9, 2), 3.980, 95.975778, 4.161),
])
def test_tbill_treasury_published_investment_rates(cusip, issue, maturity, high_rate, price, published):
    r, y = (maturity - issue).days, H.year_days(issue)
    assert H.bill_price(high_rate, r) == price
    assert round(H.investment_rate(price, r, y) * 100, 3) == published
    assert round(H.investment_rate_bisect(price, r, y) * 100, 3) == published


def test_tbill_year_length():
    assert H.year_days(date(2023, 6, 15)) == 366  # the year to 2024-06-15 holds 29 Feb 2024
    assert H.year_days(date(2027, 3, 4)) == 366
    assert H.year_days(date(2024, 2, 29)) == 365  # the issue day itself does not count
    assert H.year_days(date(2024, 3, 7)) == 365
    assert H.year_days(date(2026, 10, 1)) == 365


# ------------------------------------------------------------------ hand anchors: FRN

def test_frn_money_market_conversion():
    # 31 CFR 356 Appendix B (FRN issue example, July 2012): a 0.095% 13-week high rate is an index
    # rate of 0.095022819%; ledger-models: 4.215% over 91 days -> 4.2604%.
    assert round(H.mmy(0.095, 91) * 100, 9) == 0.095022819
    assert round(H.mmy(4.215, 91) * 100, 4) == 4.2604


def test_frn_lockout_excludes_monday_auction_before_wednesday_payment():
    # valuation-service golden case lockout-monday-auction-excluded (31 CFR 356 App. B C.3):
    # period 2028-10-31 .. 2029-01-31 (Wednesday), weekly 4.000% auctions, then Monday 2029-01-29
    # at 5.000%: locked out, so 92 days at 4.0408576% -> 1.0326636 per 100.
    start, end = date(2028, 10, 31), date(2029, 1, 31)
    hol = [date(2028, 11, 23), date(2028, 12, 25), date(2029, 1, 1), date(2029, 1, 15)]
    auctions, mon = [], date(2028, 10, 23)
    while mon < date(2029, 1, 29):
        a = mon + timedelta(1) if mon in hol else mon
        auctions.append((a, 4.0, mon + timedelta(3), mon + timedelta(94)))
        mon += timedelta(7)
    auctions.append((date(2029, 1, 29), 5.0, date(2029, 2, 1), date(2029, 5, 3)))
    paid = H.frn_interest(start, end, end, auctions, 0.0, hol)
    assert abs(paid - 1.0326636089) < 1e-7
    assert H.frn_interest(start, end, end, auctions, 0.0, hol, lockout=False) > paid + 1e-4


def test_frn_zero_floor_is_daily():
    # index 0.010% (money-market 0.0100025%) with spread -0.050%: every day accrues zero
    start, end = date(2021, 1, 31), date(2021, 4, 30)
    auctions = [(date(2021, 1, 25), 0.01, date(2021, 1, 28), date(2021, 4, 29))]
    assert H.frn_interest(start, end, end, auctions, -0.05, []) == 0.0
    assert H.frn_interest(start, end, end, auctions, -0.05, [], floor=False) < 0


# ------------------------------------------------------------------ hand anchors: TIPS

def test_tips_cfr_interest_payment_example():
    # 31 CFR 356 Appendix B: 3 7/8% TIPS, Ref CPI 164 at issue and 166.2 on 15 Jul 1999: index ratio
    # 1.01341, principal $101,341 on $100,000, interest payment $1,963.48.
    ratio = B.round_half_up(166.2 / 164, 5)
    assert ratio == 1.01341
    assert round(100_000 * ratio * 0.03875 / 2, 2) == 1963.48


def test_tips_deflation_coupon_hand_worked():
    # hand-worked: base Ref CPI 320.00000, Ref CPI on the payment date 316.80000 -> ratio 0.99000;
    # a 1 1/4% TIPS pays 1,000,000 x 0.625% x 0.99 = $6,187.50 (no par floor on interest) and repays
    # $1,000,000 (not $990,000) at maturity if the final ratio is still 0.99.
    ratio = B.round_half_up(316.8 / 320.0, 5)
    assert ratio == 0.99
    assert round(1_000_000 * 1.25 / 200 * ratio, 2) == 6187.50
    assert 1_000_000 * max(ratio, 1.0) == 1_000_000


# ------------------------------------------------------------------ hand anchors: callable

def test_negative_yield_to_call_hand_worked():
    # settle on a coupon date, one year (two periods) to a par call on an 8% bond: at -10% a year
    # (-5% a period) the price is 4/0.95 + 104/0.95^2 = 119.445983.
    settle, call = date(2026, 6, 15), date(2027, 6, 15)
    price = 4 / 0.95 + 104 / 0.95 ** 2
    assert round(price, 6) == 119.445983
    b = B.Bond(8.0, call, settle, "30/360-us")
    assert abs(b.yield_from_clean(price) + 0.10) < 1e-10
    qb = B.ql_bond(8.0, call, settle, "30/360-us")
    q = ql.BondFunctions.bondYield(qb, ql.BondPrice(price, ql.BondPrice.Clean), ql.Thirty360(ql.Thirty360.USA),
                                   ql.Compounded, ql.Semiannual, B.qd(settle), 1e-13, 1000, -0.1)
    assert abs(q + 0.10) < 1e-9


# ------------------------------------------------------------------ hand anchors: odd coupons, EOM

def test_cfr_short_first_coupon_price():
    # 31 CFR 356 App. B II.B: 8 1/2% 2-year note issued 2 Apr 1990, due 31 Mar 1992, first payment
    # 30 Sep 1990 (r = 181, s = 183), at 8.59% -> 99.838183 (Treasury's simple first fraction).
    o = H.OddBond(8.5, date(1990, 4, 2), date(1992, 3, 31), date(1990, 9, 30), date(1990, 4, 2))
    assert o.accrued == 0
    assert round(o.dirty(0.0859, treasury=True), 6) == 99.838183
    assert round(o.first_coupon, 10) == round(4.25 * 181 / 183, 10)


def test_cfr_long_first_coupon_price():
    # 31 CFR 356 App. B II.C: 8 1/2% note issued 1 Mar 1990, due 15 May 1995, first payment
    # 15 Nov 1990 (r = 75, s = 181), at 8.53% -> 99.805118.
    o = H.OddBond(8.5, date(1990, 3, 1), date(1995, 5, 15), date(1990, 11, 15), date(1990, 3, 1))
    assert round(o.dirty(0.0853, treasury=True), 6) == 99.805118


def test_cfr_odd_coupon_amounts_and_reopening_accrued():
    # 31 CFR 356 App. B I: short first coupon 8 3/8% issued 2 Jul 1990, paid 31 Dec 1990: 182/184 of
    # a half-year; long first coupon 7 7/8% issued 3 Dec 1990, paid 15 Aug 1991: $55.210597810 per
    # $1,000; 10 3/4% bond issued 2 Jul 1985 (first payment 15 Feb 1986) reopened 4 Nov 1985:
    # accrued $36.727983109 per $1,000 over two half-years.
    o = H.OddBond(8.375, date(1990, 7, 2), date(1992, 12, 31), date(1990, 12, 31), date(1990, 7, 3))
    assert abs(o.first_coupon - 8.375 / 2 * 182 / 184) < 1e-12
    o = H.OddBond(7.875, date(1990, 12, 3), date(2000, 8, 15), date(1991, 8, 15), date(1991, 1, 3))
    assert abs(o.first_coupon * 10 - 55.210597810) < 5e-8  # CFR rounds the daily decimal
    o = H.OddBond(10.75, date(1985, 7, 2), date(2005, 8, 15), date(1986, 2, 15), date(1985, 11, 4))
    assert abs(o.accrued * 10 - 36.727983109) < 1e-7
    qb, _ = H.ql_odd_bond(10.75, date(1985, 7, 2), date(2005, 8, 15), date(1986, 2, 15), True)
    assert abs(qb.accruedAmount(ql.Date(4, 11, 1985)) * 10 - 36.727983109) < 1e-7


def test_end_of_month_schedule():
    # Treasury's end-of-month rule: a note due 29 Feb 2032 pays on 31 Aug and the last day of Feb
    q = H.eom_dates(date(2032, 2, 29), date(2030, 9, 1))
    assert q == [date(2030, 8, 31), date(2031, 2, 28), date(2031, 8, 31), date(2032, 2, 29)]
    wrong = H.rolled_dates(date(2032, 2, 29), date(2031, 2, 28), date(2030, 9, 1))
    assert date(2031, 8, 28) in wrong  # the no-EOM roll a model may make


def test_sifma_calendar_and_ambiguous_days():
    assert H.easter(2026) == date(2026, 4, 5)
    assert date(2025, 4, 18) in H.SIFMA  # Good Friday 2025: full close
    assert date(2026, 4, 3) not in H.SIFMA  # Good Friday 2026: early close only
    assert date(2023, 11, 10) not in H.SIFMA  # Veterans Day on a Saturday is not moved
    assert date(2023, 11, 10) in H.ambiguous_days(date(2023, 11, 6), date(2023, 11, 14))
    assert not H.ambiguous_days(date(2026, 11, 20), date(2026, 11, 30))  # Thanksgiving agrees
