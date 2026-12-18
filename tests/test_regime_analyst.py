"""Regime-change analyst templates: schema, files, two-way agreement, distinct variants, the raw files'
provenance and hand anchors from Treasury's and SIFMA's own publications.

valuation-service replies are replayed from tests/fixtures/regime_analyst.json, so these tests run
offline. To refresh the fixtures after a template change:

    VB_FINTEKKERS=record .venv/bin/python -m pytest tests/test_regime_analyst.py
"""
import csv
import io
import json
import os
import re
from datetime import date
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from valuation_bench import fintekkers as fk
from valuation_bench.core import REGISTRY, agree, generate
from valuation_bench.prompt import render
from valuation_bench.templates import regime_analyst as R

ROOT = Path(__file__).resolve().parent.parent
VALIDATOR = Draft202012Validator(json.loads((ROOT / "schema" / "task.schema.json").read_text()))
FIXTURES = ROOT / "tests" / "fixtures" / "regime_analyst.json"
TIPS_T, JT_T = "bonds.missing-cpi-tips-analyst", "bonds.juneteenth-settlement-analyst"
SEED, PER_TEMPLATE = 1, {TIPS_T: 3, JT_T: 3}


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


def rows(inst, name):
    text = next(f for f in inst.files if f.name == name).data.decode()
    assert text.startswith("# SYNTHETIC TRADES")  # labelled in the file itself
    return list(csv.DictReader(io.StringIO("\n".join(ln for ln in text.splitlines() if not ln.startswith("#")))))


def test_two_analyst_templates_at_level_4():
    for n in PER_TEMPLATE:
        t = REGISTRY[n]
        assert t.area == "bonds" and t.level == 4


@pytest.mark.parametrize("name", list(PER_TEMPLATE))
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
        assert all(o.name.rsplit("_", 1)[-1] in inst.question.lower() for o in inst.outputs)
        assert sum(len(f.data) for f in inst.files) <= 300_000
        assert "## Data files" in render(inst.task_json(False), "analyst")
        tol = {o.name: o for o in inst.outputs}
        assert len(inst.variants) >= 4, f"{inst.id}: too few variants"
        for vname, alt in inst.variants.items():
            assert re.fullmatch(r"[a-z0-9]+(-[a-zA-Z0-9+]+)*", vname), vname
            for k, v in alt.items():
                if isinstance(v, str):
                    assert v != inst.answers[k], (vname, k)
                    continue
                o = tol[k]
                assert abs(v - inst.answers[k]) > o.tolerance.allowance(inst.answers[k], o.unit), (vname, k)
        ids.add(inst.id)
    assert len(ids) == PER_TEMPLATE[name]


@pytest.mark.parametrize("name", list(PER_TEMPLATE))
def test_the_question_never_names_the_regime_change(name):
    for inst in insts(name):
        text = render(inst.task_json(False), "analyst").lower()  # the prompt (ids carry the template name)
        for word in ("juneteenth", "holiday", "shutdown", "lapse", "fallback", "contingency", "october 2025",
                     "appendix", "sifma"):
            assert word not in text, (inst.id, word)


# ------------------------------------------------------------------ A. the missing October 2025 CPI

def test_cpi_file_is_bls_as_published_with_the_october_gap():
    lines = R.cpi_lines()
    assert lines[0].startswith("series_id")
    oct25 = [ln for ln in lines if "\t2025\tM10\t" in ln]
    assert len(oct25) == 1 and oct25[0].split("\t")[3].strip() == "-" and oct25[0].split("\t")[4].strip() == "X"
    assert all(ln.endswith("\r") for ln in lines)  # BLS's CRLF kept
    assert any("\tM13\t" in ln for ln in lines)  # annual averages kept, as BLS has them
    assert (R.DATA / "regime" / "cu.footnote").read_bytes().decode().split("\n")[2] == \
        "X\tData unavailable due to the 2025 lapse in appropriations\r"
    cpi = R.bls_cpi()
    assert cpi[(2025, 10)] is None and max(cpi) == (2026, 1)


def test_appendix_b_fallback_hand_anchor_treasury_325_604():
    # Treasury SPL_20251126_1: "the index number for October 2025 is 325.604" (31 CFR 356 App. B I.B.4(iv):
    # CPI_M = CPI_M-1 x [CPI_M-1 / CPI_M-13]^(1/12) = 324.800 x (324.800 / 315.301)^(1/12)).
    filled = R.appendix_b_fill(R.bls_cpi())
    assert filled[(2025, 10)] == Decimal("325.604")
    assert filled[(2025, 9)] == Decimal("324.800") and filled[(2025, 11)] == Decimal("324.122")


@pytest.mark.parametrize("day, ref, cusip, base, ratio", [
    # TreasuryDirect CPI_20251126.pdf (December 2025) and CPI_20251218.pdf (January 2026) tables
    (date(2025, 12, 1), "324.80000", "912810FD5", "161.74000", "2.00816"),
    (date(2025, 12, 15), "325.16310", "912810FD5", "161.74000", "2.01041"),
    (date(2025, 12, 31), "325.57806", "912810FD5", "161.74000", "2.01297"),
    (date(2026, 1, 1), "325.60400", "912810FD5", "161.74000", "2.01313"),
    (date(2026, 1, 2), "325.55619", "912810FD5", "161.74000", "2.01284"),
    (date(2026, 1, 2), "325.55619", "91282CPH8", "323.46710", "1.00646"),
    (date(2026, 1, 15), "324.93471", "912810FD5", "161.74000", "2.00899"),
])
def test_ref_cpi_and_index_ratio_match_treasury_tables(day, ref, cusip, base, ratio):
    filled = R.appendix_b_fill(R.bls_cpi())
    rc = R.ref_cpi(day, filled)
    assert rc == Fraction(ref)
    assert R.r5(rc / Fraction(base)) == Fraction(ratio)
    assert R.r5(Fraction(R.tips_records()[cusip]["ref_cpi_on_dated_date"])) == Fraction(base)


def test_valuation_service_fills_october_like_treasury():
    # FinTekkers VS-163: with October 2025 absent from the readings the service uses 325.604 and warns.
    published = {k: v for k, v in R.bls_cpi().items() if v is not None}
    rep = fk.value({"product_type": "TIPS", "coupon": 3.625, "frequency": 2, "day_count": "ACT_ACT_ICMA",
                    "issue_date": "1998-04-15", "maturity_date": "2028-04-15", "settlement": "2025-12-15",
                    "clean_price": 100.0, "face": 1_000_000.0, "base_cpi": 161.74,
                    "cpi": [[y, m, float(v)] for (y, m), v in sorted(published.items())],
                    "measures": [R.RC, R.RI, R.AI]})
    assert rep["measures"][R.RC] == 325.1631 and rep["measures"][R.RI] == 2.01041
    assert any("325.604" in w for w in rep["warnings"])
    # accrued: 3 5/8 coupon, 61 of 182 days (15 Oct 2025 - 15 Apr 2026), x the index ratio
    assert abs(rep["measures"][R.AI] - 1_000_000 * 0.018125 * 61 / 182 * 2.01041) < 0.005


def test_tips_trades_cross_the_gap_and_variants_name_the_mistakes():
    for inst in insts(TIPS_T):
        trades = rows(inst, "tips_trades.csv")
        settles = sorted(date(int(r["Settle Date"][6:]), int(r["Settle Date"][:2]), int(r["Settle Date"][3:5]))
                         for r in trades)
        assert settles[0] < date(2025, 12, 1) and settles[-1] > date(2026, 2, 1)
        sampled = [o.name[len("ref_cpi_"):] for o in inst.outputs if o.name.startswith("ref_cpi_")]
        assert len(sampled) == 5
        by_id = {r["Trade ID"].lower(): r for r in trades}
        months = [by_id[k]["Settle Date"][:2] for k in sampled]
        assert "12" in months and "01" in months  # inside the window that needs October 2025
        for k in sampled:
            assert inst.answers[f"accrued_{k}"] > 0
        for name in ("october-interpolated", "september-carried-forward", "october-zero", "last-monthly-change",
                     "lag-2-months", "accrued-not-adjusted"):
            assert name in inst.variants, (inst.id, name)
        # outside the window October's value never matters
        early = [k for k in sampled if by_id[k]["Settle Date"][:2] in ("10", "11")]
        assert early and all(f"ref_cpi_{k}" not in inst.variants["september-carried-forward"] for k in early)


# ------------------------------------------------------------------ B. Juneteenth

def test_own_calendar_juneteenth_regimes():
    # Fed 17 Jun 2021 / NY Fed 18 Jun 2021: no fixed-income close on Fri 18 Jun 2021 (Juneteenth fell on a
    # Saturday); SIFMA 14 Jul 2021: full close Mon 20 Jun 2022; SIFMA 5 Jun 2023: Mon 19 Jun 2023.
    assert R.settle_on(date(2021, 6, 17), R.own_holidays(2021)) == date(2021, 6, 18)
    assert R.settle_on(date(2021, 6, 18), R.own_holidays(2021)) == date(2021, 6, 21)
    assert R.settle_on(date(2022, 6, 16), R.own_holidays(2022)) == date(2022, 6, 17)
    assert R.settle_on(date(2022, 6, 17), R.own_holidays(2022)) == date(2022, 6, 21)
    assert R.settle_on(date(2023, 6, 16), R.own_holidays(2023)) == date(2023, 6, 20)
    assert R.settle_on(date(2027, 6, 17), R.own_holidays(2027)) == date(2027, 6, 21)  # SIFMA: Fri 18 Jun 2027
    assert date(2021, 6, 18) in R.own_holidays(2021, "federal")
    assert date(2022, 6, 17) in R.own_holidays(2022, "friday")
    assert not any(d.month == 6 and d.day >= 17 for d in R.own_holidays(2022, "none") if d.day <= 21)


@pytest.mark.parametrize("trade, settle", [("2021-06-17", "2021-06-18"), ("2021-06-18", "2021-06-21"),
                                           ("2022-06-16", "2022-06-17"), ("2022-06-17", "2022-06-21")])
def test_valuation_service_calendar_is_year_aware(trade, settle):
    # T 1 5/8 05/15/30 (912828ZQ6), T+1 on US_SIFMA. Accrued: 1.625/2 x days from 15 May / 184.
    rep = fk.value({"product_type": "TREASURY_NOTE", "coupon": 1.625, "frequency": 2, "day_count": "ACT_ACT_ICMA",
                    "issue_date": "2020-05-15", "maturity_date": "2030-05-15", "trade_date": trade,
                    "settlement_lag": 1, "clean_price": 100.0, "face": 1_000_000.0, "measures": [R.AI]})
    assert rep["settlement_date"] == settle
    days = (date.fromisoformat(settle) - date(int(settle[:4]), 5, 15)).days
    assert abs(rep["measures"][R.AI] - 1_000_000 * 0.008125 * days / 184) < 0.005


def test_blotters_hold_the_juneteenth_trades():
    for inst in insts(JT_T):
        b21, b22 = rows(inst, "blotter_2021-06.csv"), rows(inst, "blotter_2022-06.csv")
        assert {"06/17/2021", "06/18/2021"} <= {r["TradeDate"] for r in b21}
        assert {"06/16/2022", "06/17/2022"} <= {r["TradeDate"] for r in b22}
        assert all(r["SettleDate"] == "" and r["SettleType"] == "REG" for r in b21 + b22)
        assert "06/20/2022" not in {r["TradeDate"] for r in b22}  # market closed: FedInvest file empty
        by_day = {r["TradeDate"]: r["TradeID"] for r in b21 + b22 if f"settle_{r['TradeID']}" in inst.answers}
        assert inst.answers[f"settle_{by_day['06/17/2021']}"] == "2021-06-18"
        assert inst.answers[f"settle_{by_day['06/18/2021']}"] == "2021-06-21"
        assert inst.answers[f"settle_{by_day['06/16/2022']}"] == "2022-06-17"
        assert inst.answers[f"settle_{by_day['06/17/2022']}"] == "2022-06-21"
        for name in ("juneteenth-2021-closed", "juneteenth-2022-not-observed", "juneteenth-2022-observed-friday",
                     "settle-T+2", "clean-invoice"):
            assert name in inst.variants, (inst.id, name)
        assert inst.variants["juneteenth-2021-closed"][f"settle_{by_day['06/17/2021']}"] == "2021-06-21"
        assert inst.variants["juneteenth-2022-not-observed"][f"settle_{by_day['06/17/2022']}"] == "2022-06-20"


def test_prices_are_fedinvest_end_of_day_and_notes_regular():
    p = R.prices()
    assert "2022-06-20" not in p["eod"] and "2021-06-18" in p["eod"]  # FedInvest: no prices on 20 Jun 2022
    assert all(Fraction(n["rate"]) * 800 == int(Fraction(n["rate"]) * 800) for n in p["notes"].values())
    assert set(p["tips"]) <= set(R.tips_records())
