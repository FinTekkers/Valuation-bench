"""Desk analyst data templates: schema, files, two-way agreement, distinct variants, the raw files'
provenance and hand anchors.

valuation-service replies are replayed from tests/fixtures/desk_analyst.json, so these tests run
offline. To refresh the fixtures after a template change:

    VB_FINTEKKERS=record .venv/bin/python -m pytest tests/test_desk_analyst.py
"""
import csv
import io
import json
import os
import re
from datetime import date
from fractions import Fraction
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from valuation_bench import fintekkers as fk
from valuation_bench.core import REGISTRY, agree, generate
from valuation_bench.prompt import render
from valuation_bench.templates import desk_analyst as D
from valuation_bench.templates.chained import basis_closed_form, vs_lots

ROOT = Path(__file__).resolve().parent.parent
VALIDATOR = Draft202012Validator(json.loads((ROOT / "schema" / "task.schema.json").read_text()))
FIXTURES = ROOT / "tests" / "fixtures" / "desk_analyst.json"
TEMPLATES = ["bonds.blotter-pnl-analyst", "bonds.fedinvest-bad-day-analyst"]
SEED, PER_TEMPLATE = 1, {"bonds.blotter-pnl-analyst": 3, "bonds.fedinvest-bad-day-analyst": 2}


@pytest.fixture(autouse=True)
def _replay(monkeypatch):
    monkeypatch.setenv("VB_FINTEKKERS_FIXTURES", str(FIXTURES))
    if os.environ.get("VB_FINTEKKERS") != "record":
        monkeypatch.setenv("VB_FINTEKKERS", "replay")


_insts: dict = {}


def insts(name):
    if name not in _insts:
        _insts[name] = [generate(REGISTRY[name], SEED, i) for i in range(PER_TEMPLATE[name])]
    return _insts[name]


def test_two_analyst_templates_at_level_4():
    for n in TEMPLATES:
        t = REGISTRY[n]
        assert t.area == "bonds" and t.level == 4


@pytest.mark.parametrize("name", TEMPLATES)
def test_instances_are_valid_analyst_only_and_checked(name):
    ids = set()
    for inst in insts(name):
        agree(inst)
        for with_answers in (True, False):
            task = inst.task_json(with_answers)
            errors = list(VALIDATOR.iter_errors(task))
            assert not errors, errors[0].message
            assert task["tracks"] == ["analyst"]
            assert [f["name"] for f in task["files"]] == [f.name for f in inst.files]
        assert inst.sources and inst.question and inst.level == 4
        assert 8 <= len(inst.outputs) <= 25
        assert set(inst.answers) == {o.name for o in inst.outputs} == set(inst.check)
        assert all(o.name in inst.question for o in inst.outputs)
        assert sum(len(f.data) for f in inst.files) <= 300_000
        assert "## Data files" in render(inst.task_json(False), "analyst")
        tol = {o.name: o for o in inst.outputs}
        assert len(inst.variants) >= 4, f"{inst.id}: too few variants"
        for vname, alt in inst.variants.items():
            assert re.fullmatch(r"[a-z0-9]+(-[a-zA-Z0-9+]+)*", vname), vname
            for k, v in alt.items():
                o = tol[k]
                assert abs(v - inst.answers[k]) > o.tolerance.allowance(inst.answers[k], o.unit), (vname, k)
        ids.add(inst.id)
    assert len(ids) == PER_TEMPLATE[name]


# ------------------------------------------------------------------ blotter

def blotter_rows(inst):
    text = next(f for f in inst.files if f.name == "blotter.csv").data.decode()
    lines = text.splitlines()
    assert lines[0].startswith("# SYNTHETIC TRADES")  # labelled in the file itself
    return list(csv.DictReader(io.StringIO("\n".join(ln for ln in lines if not ln.startswith("#")))))


def test_blotter_has_the_messy_cases_it_promises():
    for inst in insts("bonds.blotter-pnl-analyst"):
        R = date.fromisoformat(inst.market["report_date"])
        rows = blotter_rows(inst)
        settles = [date(int(r["Settle Date"][6:]), int(r["Settle Date"][:2]), int(r["Settle Date"][3:5])) for r in rows]
        assert any(s > R for s in settles), "a trade unsettled at the report date"
        assert sum(r["Status"] == "CANCELLED" for r in rows) == 1
        assert sum(r["Side"] == "SELL" for r in rows) == 1
        assert any(re.fullmatch(r"\d+-\d{2}[+\d]?", r["Price"]) for r in rows) or len(rows) < 6
        assert inst.answers["coupons_received"] > 0
        price_file = next(f for f in inst.files if f.name.startswith("fedinvest_"))
        assert price_file.data == D.raw(f"fedinvest_{R}.csv.gz")  # the real file, unchanged
        # partial sale: the sold bond keeps an open position
        assert next(v for k, v in inst.answers.items() if k.startswith("adjusted_basis_")) > 100


def test_blotter_variants_explain_the_common_mistakes():
    for inst in insts("bonds.blotter-pnl-analyst"):
        v = inst.variants
        for name in ("clean-market-value", "lifo-not-fifo", "no-amortisation", "included-cancelled-trade",
                     "clean-pnl"):
            assert name in v, (inst.id, name)
        assert "market_value_td" in v["settlement-date-positions"] or not any(
            k.startswith("face_td_") and inst.answers[k] != inst.answers[k.replace("_td_", "_sd_")]
            for k in inst.answers)


def test_accrued_hand_anchor_6_25_may_2030():
    # 31 CFR 356 Appendix B, I.A: accrued = (coupon / 2) x days since the last coupon / days in the period.
    # T 6 1/4 05/15/30 settling 3 Dec 2026: 18 days of the 181-day period 15 Nov 2026 - 15 May 2027.
    row = D.fedinvest("fedinvest_2026-12-03.csv.gz")["912810FM5"]
    assert row.coupon == 6.25 and row.maturity == date(2030, 5, 15)
    want = Fraction(625, 200) * 18 / 181
    assert abs(D.ql_accrued(row, date(2026, 12, 3)) - want) < Fraction(1, 10**10)
    reply = fk.value(D.vreq(row, date(2026, 12, 3), row.eod, 1_000_000, [D.MV, D.AI]))
    assert abs(reply["measures"][D.AI] - float(want) * 10_000) < 0.005
    assert abs(reply["measures"][D.MV] - (float(Fraction(row.eod)) + float(want)) * 10_000) < 0.01


def test_premium_amortisation_hand_anchor_reg_1_171_2_example_1():
    # Treas. Reg. §1.171-2(f) Example 1: $110,000 for a 7-year 10% annual-pay bond, $100,000 principal;
    # yield 8.07% compounded annually; premium allocable to the first annual accrual period $1,118.17,
    # so the adjusted basis after one year is $108,881.83 (108.88183 per 100). Dates moved to 2027-2034.
    req = {"product_type": "CORP_BOND", "coupon": 10.0, "frequency": 1, "day_count": "ACT_ACT_ICMA",
           "issue_date": "2027-02-01", "maturity_date": "2034-02-01", "settlement": "2028-02-01",
           "clean_price": 100.0, "face": 100000.0, "measures": ["ADJUSTED_COST_BASIS"],
           "lots": [["2027-01-29", 100000.0, 110.0]]}  # traded Fri 29 Jan, settles T+1 Mon 1 Feb 2027
    assert abs(fk.measure(vs_lots(req), "ADJUSTED_COST_BASIS") - 108.88183) < 1e-4
    assert abs(basis_closed_form(10.0, date(2034, 2, 1), date(2027, 2, 1), 110.0, date(2028, 2, 1), f=1)
               - 108.88183) < 1e-4


def test_fifo_lots_partial_sale():
    t = [D.Trade("1", date(2026, 11, 2), date(2026, 11, 3), "BUY", "X", 1_000_000, Fraction(101)),
         D.Trade("2", date(2026, 11, 9), date(2026, 11, 10), "BUY", "X", 2_000_000, Fraction(102)),
         D.Trade("3", date(2026, 12, 3), date(2026, 12, 4), "SELL", "X", 1_500_000, Fraction(103))]
    td, rel = D.lots_after(t, "trade", date(2026, 12, 3))
    sd, rel_sd = D.lots_after(t, "settle", date(2026, 12, 3))
    assert td == {"X": [(date(2026, 11, 10), 1_500_000, 102)]}
    assert [(x[1], x[2]) for x in rel] == [(date(2026, 11, 3), 1_000_000), (date(2026, 11, 10), 500_000)]
    assert sum(q for _, q, _ in sd["X"]) == 3_000_000 and rel_sd == []
    td_lifo, _ = D.lots_after(t, "trade", date(2026, 12, 3), lifo=True)
    assert td_lifo == {"X": [(date(2026, 11, 3), 1_000_000, 101), (date(2026, 11, 10), 500_000, 102)]}


# ------------------------------------------------------------------ bad FedInvest day

def test_bad_day_file_is_the_4_dec_file_as_loaded():
    rows = D.fedinvest(D.BAD_FILE)
    assert len(rows) == 465 and all(r.eod == "0.000000" for r in rows.values())
    # FinTekkers' price DB (read 18 Dec 2026) holds bid 99.84375 only for T 1 3/4 12/31/26 on 4 Dec,
    # and bid 100.125 / ask 100.15625 for T 4 7/8 10/31/30: SELL is the bid, BUY the ask (MDI-183).
    assert D.fk_price(rows["912828YX2"]) == (99.84375, "BID")
    assert D.fk_price(rows["91282CJG7"]) == (100.140625, "DERIVED_MID")
    assert D.own_price(rows["91282CJG7"]) == (100.140625, "DERIVED_MID")
    assert D.fk_price(None) is None and D.own_price(None) is None
    prev = D.fedinvest(D.PREV_FILE)
    assert all(Fraction(r.eod) > 0 for r in prev.values())
    assert set(prev) == set(rows) and not set(D.MATURED) & set(rows)


def test_bad_day_lists_flagged_single_sided_and_bracketing_securities():
    for inst in insts("bonds.fedinvest-bad-day-analyst"):
        listed = [x["cusip"] for x in inst.instrument["watch_list"]]
        assert len(listed) == 15 == len(set(listed))
        assert inst.answers["n_flagged"] == sum(c in D.MATURED for c in listed) >= 1
        assert inst.answers["n_single_side"] >= 2
        assert inst.answers["par_2y"] < inst.answers["par_10y"] + 1  # sane curve levels
        for T in D.TENORS:
            assert 3 < inst.answers[f"par_{T}y"] < 7
            assert abs(inst.answers[f"par_{T}y_change"]) < 30
        assert "eod-carried-forward" in inst.variants and "settle-T+0" in inst.variants


def test_par_at_coupon_hand_anchor():
    # A bond priced at par on a coupon date yields its coupon (Fabozzi, Bond Markets, ch. 3): the
    # 4 7/8 10/31/30 note at 100 settling on its 30 Apr 2027 coupon date yields 4.875%.
    row = D.fedinvest(D.BAD_FILE)["91282CJG7"]
    reply = fk.value(D.vreq(row, date(2027, 4, 30), 100, 1_000_000, [D.YTM]))
    assert abs(reply["measures"][D.YTM] - 0.04875) < 1e-10
