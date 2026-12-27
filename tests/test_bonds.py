"""Bond templates: schema, two-way agreement, distinct variants and hand anchors.

valuation-service replies are replayed from tests/fixtures/fintekkers.json, so
these tests run offline. To refresh the fixtures after a template change:

    VB_FINTEKKERS=record .venv/bin/python -m pytest tests/test_bonds.py
"""
import json
import math
import os
import re
from datetime import date
from pathlib import Path

import pytest
import QuantLib as ql
from jsonschema import Draft202012Validator

from valuation_bench import fintekkers as fk
from valuation_bench.core import REGISTRY, agree, generate
from valuation_bench.templates import bonds as B
from valuation_bench.templates import load_all

ROOT = Path(__file__).resolve().parent.parent
VALIDATOR = Draft202012Validator(json.loads((ROOT / "schema" / "task.schema.json").read_text()))
load_all()
TEMPLATES = sorted(n for n in REGISTRY if n.startswith("bonds.") and not n.endswith(("-hard", "-chained", "-analyst")))  # v0.1; v0.2 in test_bonds_hard.py, test_chained.py and the analyst tests
SEED, PER_TEMPLATE = 1, 4


@pytest.fixture(autouse=True)
def _replay(monkeypatch):
    if os.environ.get("VB_FINTEKKERS") != "record":
        monkeypatch.setenv("VB_FINTEKKERS", "replay")


def test_eight_templates_registered():
    assert len(TEMPLATES) == 8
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
            assert re.fullmatch(r"[a-z0-9]+(-[a-zA-Z0-9+]+)*", vname), vname  # kebab-case, "settle-T+0"
            for k, v in alt.items():
                a = inst.answers[k]
                if isinstance(a, str):
                    assert v != a
                else:
                    assert abs(v - a) > tol[k].tolerance.allowance(a, tol[k].unit), (vname, k)
        ids.add(inst.id)
        firsts.add(json.dumps(inst.answers, sort_keys=True))
    assert len(ids) == len(firsts) == PER_TEMPLATE  # distinct tasks per seed


@pytest.mark.parametrize("name", TEMPLATES)
def test_generation_is_deterministic(name):
    a, b = generate(REGISTRY[name], SEED, 0), generate(REGISTRY[name], SEED, 0)
    assert a.task_json(True) == b.task_json(True)


def test_answers_cite_the_valuation_service_where_it_computes_them():
    for name in TEMPLATES:
        inst = generate(REGISTRY[name], SEED, 0)
        answers_src = inst.sources[0]
        if name == "bonds.frn-lockout":  # valuation-service differs on the reset date (reported)
            assert fk.SERVICE not in answers_src
        else:
            assert fk.SERVICE in answers_src, name


def test_replay_miss_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("VB_FINTEKKERS", "replay")
    monkeypatch.setenv("VB_FINTEKKERS_FIXTURES", str(tmp_path / "none.json"))
    with pytest.raises(fk.NotRecorded):
        fk.value({"product_type": "TBILL", "never": "recorded"})


# ------------------------------------------------------------------ hand anchors

def test_accrued_hull_example():
    # Hull, Options, Futures and Other Derivatives, "Day count conventions": 8% bond, coupons
    # Mar 1 / Sep 1; interest earned Mar 1 to Jul 3 is 124/184 x 4 = 2.6957 (actual/actual,
    # Treasury) and 122/180 x 4 = 2.7111 (30/360, corporate).
    prev, nxt, settle = date(2010, 3, 1), date(2010, 9, 1), date(2010, 7, 3)
    n, f = B.accrual("act/act-icma", prev, nxt, settle, 2)
    assert n == 124 and round(4 * f, 4) == 2.6957
    n, f = B.accrual("30/360-us", prev, nxt, settle, 2)
    assert n == 122 and round(4 * f, 4) == 2.7111
    assert ql.Thirty360(ql.Thirty360.USA).dayCount(B.qd(prev), B.qd(settle)) == 122
    b = B.Bond(8.0, date(2015, 9, 1), settle, "30/360-us")
    assert round(b.accrued, 4) == 2.7111


def test_price_fabozzi_example():
    # Fabozzi, Bond Markets, Analysis and Strategies: a 20-year 10% semiannual bond at an 11%
    # required yield is priced at $919.77 per $1,000 (91.977 per 100).
    b = B.Bond(10.0, date(2046, 1, 15), date(2026, 1, 15), "act/act-icma")
    assert b.n == 40 and b.w == 1.0
    assert abs(b.dirty(0.11) - 91.977) < 0.001
    assert abs(b.yield_from_clean(91.9770) - 0.11) < 1e-6


def test_duration_fabozzi_example():
    # Fabozzi: a 5-year 9% coupon bond priced at par (9% yield) has a Macaulay duration of
    # 4.13 years and a modified duration of 3.96.
    b = B.Bond(9.0, date(2031, 6, 1), date(2026, 6, 1), "30/360-us")
    r = b.risk(0.09)
    assert abs(r["dirty"] - 100) < 1e-9
    assert round(r["macaulay"], 2) == 4.13 and round(r["modified"], 2) == 3.96
    q = B.ql_risk(B.ql_bond(9.0, date(2031, 6, 1), date(2026, 6, 1), "30/360-us"), 0.09,
                  date(2026, 6, 1), "30/360-us")
    assert abs(q["modified"] - r["modified"]) < 1e-9 and abs(q["convexity"] - r["convexity"]) < 1e-9


def test_tbill_fabozzi_example():
    # Fabozzi: a 100-day bill with face $100,000 at a discount yield of 8.75% sells for $97,569;
    # its CD-equivalent (money-market) yield is 8.97%.
    d, t = 0.0875, 100
    price = 100 * (1 - d * t / 360)
    assert round(price * 1000) == 97569
    assert round(360 * d / (360 - d * t) * 100, 2) == 8.97


def test_tips_reference_cpi_appendix_b():
    # 31 CFR 356 Appendix B: Ref CPI for 15 Jan 1997 from CPI-U Oct 1996 = 158.3 and
    # Nov 1996 = 158.6 is 158.3 + 14/31 x 0.3 = 158.43548.
    cpi = {(1996, 10): 158.3, (1996, 11): 158.6}
    assert B.round_half_up(B.ref_cpi(date(1997, 1, 15), cpi), 5) == 158.43548
    ql.Settings.instance().evaluationDate = ql.Date(15, 1, 1997)
    idx = ql.USCPI()
    idx.clearFixings()
    for (y, m), v in cpi.items():
        idx.addFixing(ql.Date(1, m, y), v)
    q = ql.CPI.laggedFixing(idx, ql.Date(15, 1, 1997), ql.Period(3, ql.Months), ql.CPI.Linear)
    assert B.round_half_up(q, 5) == 158.43548
    idx.clearFixings()


def test_tips_accrued_fintekkers_spec_example():
    # ledger-models measure.proto ACCRUED_INTEREST (TIPS) example, 91282CPU9: 1.875%, settle
    # 2026-11-06, 114 of 184 days, index ratio 1.03192 -> 5.99383 per 1,000 face.
    b = B.Bond(1.875, date(2034, 1, 15), date(2026, 11, 6), "act/act-icma")
    assert b.days == 114 and (b.next - b.prev).days == 184
    assert round(b.accrued * 1.03192 * 10, 5) == 5.99383


def test_frn_index_conversion():
    # 31 CFR 356 Appendix B money-market yield of a 13-week bill: high rate 4.215%, 91 days ->
    # 360d/(360-dt) = 4.2604% (also the ledger-models measure.proto example).
    assert round(B.mmy_of(4.215, 91) * 100, 4) == 4.2604


def test_callable_catalog_example():
    # ledger-models catalog/measures.json YIELD_TO_WORST example: 7% semiannual due 2030-06-15,
    # settle 2026-12-15, clean 104, calls 2027-12-15 @103.5, 2028-12-15 @101.75,
    # 2029-12-15 @100: yields 6.257405%, 5.694154%, 5.53459%, 5.722651% (maturity).
    settle = date(2026, 12, 15)
    cases = [(date(2027, 12, 15), 103.5, 6.257405), (date(2028, 12, 15), 101.75, 5.694154),
             (date(2029, 12, 15), 100.0, 5.53459), (date(2030, 6, 15), 100.0, 5.722651)]
    for d, px, want in cases:
        own = B.Bond(7.0, d, settle, "30/360-us", redemption=px).yield_from_clean(104.0) * 100
        q = B.ql_yield(B.ql_bond(7.0, d, settle, "30/360-us", redemption=px), 104.0, settle,
                       "30/360-us") * 100
        assert abs(own - want) < 5e-6 and abs(q - want) < 5e-6


def test_32nds_parsers():
    # Treasury quote convention: "+" is half a 32nd, "n/4" quarter 32nds.
    for q, want in (("99-16+", 99.515625), ("101-04 3/4", 101.1484375), ("98-07", 98.21875),
                    ("100-31 1/4", 100.9765625)):
        assert B.parse_32nds(q) == want == float(B.parse_32nds_check(q))


def test_holidays_and_business_days():
    h = B.us_holidays(2026)
    assert date(2026, 6, 19) in h and date(2026, 11, 26) in h and date(2026, 7, 3) in h  # Jul 4 is a Sat
    assert B.add_business_days(date(2026, 11, 25), 1, set(h)) == date(2026, 11, 27)
    assert B.np_busday(date(2026, 11, 25), 1, h) == date(2026, 11, 27)
    assert math.isclose(B.days_30_360_us(date(2026, 1, 31), date(2026, 3, 31)), 60)
