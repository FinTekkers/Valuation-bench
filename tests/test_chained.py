"""Chained (v0.2) multi-instrument bond templates: schema, two-way agreement, distinct variants,
unstated conventions, service-sourced answers and hand anchors.

valuation-service replies are replayed from tests/fixtures/fintekkers.json, so these tests run
offline. To refresh the fixtures after a template change:

    VB_FINTEKKERS=record .venv/bin/python -m pytest tests/test_chained.py
"""
import json
import os
import re
from datetime import date
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from valuation_bench import fintekkers as fk
from valuation_bench.core import REGISTRY, agree, generate
from valuation_bench.templates import bonds as B
from valuation_bench.templates import chained as C

ROOT = Path(__file__).resolve().parent.parent
VALIDATOR = Draft202012Validator(json.loads((ROOT / "schema" / "task.schema.json").read_text()))
TEMPLATES = sorted(n for n in REGISTRY if n.startswith("bonds.") and n.endswith("-chained"))
SEED, PER_TEMPLATE = 1, 4


@pytest.fixture(autouse=True)
def _replay(monkeypatch):
    if os.environ.get("VB_FINTEKKERS") != "record":
        monkeypatch.setenv("VB_FINTEKKERS", "replay")


def insts(name, n=PER_TEMPLATE):
    return [generate(REGISTRY[name], SEED, i) for i in range(n)]


def test_four_chained_templates_at_levels_3_and_4():
    assert TEMPLATES == ["bonds.lot-tax-pnl-chained", "bonds.portfolio-risk-chained", "bonds.tips-breakeven-chained",
                         "bonds.treasury-hedge-chained"]
    assert {REGISTRY[n].level for n in TEMPLATES} == {3, 4}
    assert all(REGISTRY[n].area == "bonds" for n in TEMPLATES)


@pytest.mark.parametrize("name", TEMPLATES)
def test_instances_are_valid_and_checked(name):
    ids, firsts = set(), set()
    for inst in insts(name):
        agree(inst)
        for with_answers in (True, False):
            errors = list(VALIDATOR.iter_errors(inst.task_json(with_answers)))
            assert not errors, errors[0].message
        assert inst.sources and inst.question and inst.level == REGISTRY[name].level
        assert set(inst.answers) == {o.name for o in inst.outputs} == set(inst.check)
        tol = {o.name: o for o in inst.outputs}
        assert len(inst.variants) >= 3, f"{inst.id}: too few convention variants"
        for vname, alt in inst.variants.items():
            assert re.fullmatch(r"[a-z0-9]+(-[a-zA-Z0-9+]+)*", vname), vname
            for k, v in alt.items():
                a = inst.answers[k]
                assert abs(v - a) > tol[k].tolerance.allowance(a, tol[k].unit), (vname, k)
        ids.add(inst.id)
        firsts.add(json.dumps(inst.answers, sort_keys=True))
    assert len(ids) == len(firsts) == PER_TEMPLATE


@pytest.mark.parametrize("name", TEMPLATES)
def test_generation_is_deterministic(name):
    a, b = generate(REGISTRY[name], SEED, 0), generate(REGISTRY[name], SEED, 0)
    assert a.task_json(True) == b.task_json(True)


# conventions the market implies, which a chained task must leave for the model to know
STATED = re.compile(r"act/act|actual/|30/360|/360|/365|day.?count|t\+[0-9]|holiday|interpolat|\blag\b|"
                    r"\brounded|constant.yield|ratabl|straight.line|index.ratio|semiannual|compound",
                    re.IGNORECASE)


@pytest.mark.parametrize("name", TEMPLATES)
def test_conventions_are_not_stated(name):
    for inst in insts(name):
        t = inst.task_json(False)
        text = json.dumps({k: t[k] for k in ("instrument", "market", "question", "outputs")})
        assert not STATED.search(text), (name, STATED.search(text).group(0))


def test_every_answer_comes_from_the_valuation_service():
    for name in TEMPLATES:
        inst = generate(REGISTRY[name], SEED, 0)
        assert inst.sources[0].startswith("answers: ") and fk.SERVICE in inst.sources[0], name
        assert fk.SERVICE not in inst.sources[1], name


def test_draws_hit_the_hard_cases():
    for p in insts("bonds.portfolio-risk-chained"):
        types = [s["type"] for s in p.instrument["security_master"]]
        assert 4 <= len(types) <= 6
        assert any("TIPS" in t for t in types) and any("bill" in t for t in types)
        assert any("corporate" in t for t in types) and any(t.startswith("US Treasury note") for t in types)
        assert re.search(r"\(\d|-\d", p.market["position_blotter"].split("\n", 2)[2])  # a short line
        assert p.answers["total_market_value"] > 0 and p.answers["portfolio_dv01"] > 0
    assert any(re.search(r"\d+-\d\d", p.market["position_blotter"]) for p in insts("bonds.portfolio-risk-chained"))
    hedges = insts("bonds.treasury-hedge-chained", 6)
    assert {("corporate_yield_to_maturity_pct" in h.market) for h in hedges} == {True, False}
    for h in hedges:
        assert h.answers["pnl_spread_widening"] < 0 and h.answers["cs01"] < 0
        # the hedged parallel-shift P&L is a small residual next to the unhedged spread move
        assert abs(h.answers["pnl_parallel_shift"]) < abs(h.answers["pnl_spread_widening"]) * 20
    for lt in insts("bonds.lot-tax-pnl-chained"):
        lines = lt.market["trade_blotter"].splitlines()[1:]
        sides = [ln.split()[1] for ln in lines]
        assert sides.count("BUY") == 2 and sides.count("SELL") == 1 and "CPN" in sides
        assert sides.index("SELL") == len(sides) - 1
        assert lt.answers["lot1_adjusted_basis"] > 100 and lt.answers["lot2_adjusted_basis"] > 100
        assert "no-amortisation" in lt.variants and "lifo-not-fifo" in lt.variants
    for e in insts("bonds.tips-breakeven-chained"):
        assert 0 < e.answers["real_yield"] < e.answers["nominal_yield"]
        assert e.answers["inflation_compensation_earned"] > 0


def test_lot_replay_miss_raises(monkeypatch, tmp_path):
    monkeypatch.setenv("VB_FINTEKKERS", "replay")
    monkeypatch.setenv("VB_FINTEKKERS_FIXTURES", str(tmp_path / "none.json"))
    with pytest.raises(fk.NotRecorded):
        C.vs_lots({"product_type": "TREASURY_NOTE", "lots": [["2026-01-05", 1, 101.0]], "measures": []})


# ------------------------------------------------------------------ hand anchors

def test_premium_amortisation_reg_1_171_2_example():
    # Treas. Reg. §1.171-2(f) Example 1: $110,000 for a $100,000 bond paying 10% each 1 February,
    # maturing 1 February 2006, bought 1 February 1999; yield 8.07% compounded annually. Premium
    # allocable to the first year is $1,118.17, so the basis on 1 Feb 2000 is 108.88183 per 100.
    y, _ = C.yield_to_cost(10.0, date(2006, 2, 1), date(1999, 2, 1), 110.0, f=1)
    assert round(y * 100, 2) == 8.07
    assert abs(C.basis_closed_form(10.0, date(2006, 2, 1), date(1999, 2, 1), 110.0, date(2000, 2, 1), f=1)
               - 108.88183) < 1e-5
    # ratably by day inside the year (Treas. Reg. §1.1272-1(b)(1)(iv)): 182 of 365 days on 2 Aug 1999,
    # 109.4424 as valuation-service's own test of the same example has it
    mid = C.basis_closed_form(10.0, date(2006, 2, 1), date(1999, 2, 1), 110.0, date(1999, 8, 2), f=1)
    assert abs(mid - (110 - 1.11817 * 182 / 365)) < 1e-5 and abs(mid - 109.4424) < 1e-4
    assert C.basis_closed_form(10.0, date(2006, 2, 1), date(1999, 2, 1), 110.0, date(2006, 2, 1), f=1) == 100.0


def test_lot_basis_matches_the_service_recursion_mid_period():
    # A lot settling between coupons: the closed form (price of the remaining flows at the yield to
    # cost) equals the period-by-period recursion basis x (1+y) - coupon from the first coupon date.
    c, mat, start, price = 5.0, date(2030, 1, 15), date(2025, 3, 4), 104.25
    y, flows = C.yield_to_cost(c, mat, start, price)
    prev = date(2025, 1, 15)
    w = (flows[0] - start).days / (flows[0] - prev).days
    b = price * (1 + y * w) - (c / 2 - c / 2 * (start - prev).days / (flows[0] - prev).days)
    assert abs(C.basis_closed_form(c, mat, start, price, flows[0]) - b) < 1e-9
    for _ in flows[1:3]:
        b = b * (1 + y) - c / 2
    assert abs(C.basis_closed_form(c, mat, start, price, flows[2]) - b) < 1e-9
    # straight-line amortisation is a different basis, apart by more than the task's tolerance
    asof = date(2026, 5, 5)
    assert abs(C.basis_variant(c, mat, start, price, asof, "straight-line")
               - C.basis_closed_form(c, mat, start, price, asof)) > 0.001


def test_pvbp_fabozzi_example():
    # Fabozzi, Bond Markets, Analysis and Strategies, price value of a basis point: a 9% 5-year
    # bond at a 9% yield is priced at 100.0000 and at 99.9604 at 9.01% (PVBP 0.0396 per 100).
    b = B.Bond(9.0, date(2031, 6, 1), date(2026, 6, 1), "30/360-us")
    assert abs(b.dirty(0.09) - 100) < 1e-9 and round(b.dirty(0.0901), 4) == 99.9604
    assert round(b.risk(0.09)["dv01"] / 1e4, 4) == 0.0396  # per 100 face
    # a DV01-neutral hedge of 10mm of it with itself sells 10mm
    q = B.ql_risk(B.ql_bond(9.0, date(2031, 6, 1), date(2026, 6, 1), "30/360-us"), 0.09, date(2026, 6, 1),
                  "30/360-us")
    assert abs(10_000_000 * b.risk(0.09)["dv01"] / q["dv01"] - 10_000_000) < 1


def test_dv01_spec_and_bill_examples():
    # ledger-models measure.proto DV01: ModifiedDuration x MarketValue x 0.0001; 5 x 1,000,000 -> $500.
    assert 5 * 1_000_000 * 0.0001 == 500
    # Fabozzi: a 100-day bill with face $100,000 at an 8.75% discount yield sells for $97,569.
    sec = C.Sec("bill", 0.0, date(2026, 4, 11), date(2026, 1, 1), weeks=26)
    chk = C.bill_check(sec, date(2026, 1, 1), 8.75, 100_000)
    assert round(chk["mv"]) == 97569
    # the bill's modified duration (t/365)/(1+it/365) with i its bond-equivalent yield
    i = (100 / chk["price"] - 1) * 365 / 100
    assert abs(chk["mod"] - (100 / 365) / (1 + i * 100 / 365)) < 1e-12
    assert abs(chk["dv01"] - chk["mod"] * chk["mv"] * 1e-4) < 1e-9


def test_book_duration_is_dv01_over_market_value():
    # Fabozzi: portfolio duration is the market-value-weighted average of the bonds' durations;
    # with DV01 = D x MV x 1e-4 per position that is sum(DV01) x 1e4 / sum(MV), shorts included.
    for p in insts("bonds.portfolio-risk-chained", 2):
        a = p.answers
        assert abs(a["portfolio_dv01"] * 1e4 / a["total_market_value"] - a["mv_weighted_modified_duration"]) < 1e-6


def test_tips_index_ratio_appendix_b():
    # 31 CFR 356 Appendix B: Ref CPI for 15 Jan 1997 from CPI-U Oct 1996 = 158.3 and Nov 1996 = 158.6
    # is 158.43548; against a dated-date reference CPI of 158.3 the index ratio is 1.00086.
    cpi = {(1996, 10): 158.3, (1996, 11): 158.6}
    assert C.index_ratio(date(1997, 1, 15), cpi, 158.3) == 1.00086
    assert C.ql_index_ratio(date(1997, 1, 15), cpi, 158.3) == 1.00086
    assert C.index_ratio(date(1997, 1, 15), cpi, 158.3, interp=False) == 1.0


def test_breakeven_variants():
    # breakeven = nominal - real (bp); the Fisher form (1+n/2)/(1+r/2) is smaller for positive rates
    for e in insts("bonds.tips-breakeven-chained", 2):
        a = e.answers
        assert abs(a["breakeven_bp"] - (a["nominal_yield"] - a["real_yield"]) * 100) < 1e-9
        assert e.variants["fisher-not-difference"]["breakeven_bp"] < a["breakeven_bp"]
