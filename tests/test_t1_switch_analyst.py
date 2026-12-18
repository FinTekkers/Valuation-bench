"""bonds.t1-switch-analyst: schema, files, two-way agreement, distinct variants, the raw files'
provenance, the T+2 -> T+1 switch dates and hand anchors.

valuation-service replies are replayed from tests/fixtures/t1_switch_analyst.json, so these tests
run offline. To refresh the fixtures after a template change:

    VB_FINTEKKERS=record .venv/bin/python -m pytest tests/test_t1_switch_analyst.py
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
from valuation_bench.templates import t1_switch_analyst as T
from valuation_bench.templates.chained import vs_lots

ROOT = Path(__file__).resolve().parent.parent
VALIDATOR = Draft202012Validator(json.loads((ROOT / "schema" / "task.schema.json").read_text()))
FIXTURES = ROOT / "tests" / "fixtures" / "t1_switch_analyst.json"
SEED, N = 1, 3


@pytest.fixture(autouse=True)
def _replay(monkeypatch):
    monkeypatch.setenv("VB_FINTEKKERS_FIXTURES", str(FIXTURES))
    if os.environ.get("VB_FINTEKKERS") != "record":
        monkeypatch.setenv("VB_FINTEKKERS", "replay")


_insts: list = []


def insts():
    if not _insts:
        _insts.extend(generate(REGISTRY[T.NAME], SEED, i) for i in range(N))
    return _insts


def test_registered_as_a_level_4_bonds_analyst_template():
    t = REGISTRY[T.NAME]
    assert t.area == "bonds" and t.level == 4


def test_instances_are_valid_analyst_only_and_checked():
    ids = set()
    for inst in insts():
        agree(inst)
        for with_answers in (True, False):
            task = inst.task_json(with_answers)
            errors = list(VALIDATOR.iter_errors(task))
            assert not errors, errors[0].message
            assert task["tracks"] == ["analyst"]
            assert [f["name"] for f in task["files"]] == [f.name for f in inst.files]
        assert inst.sources and inst.level == 4
        assert 8 <= len(inst.outputs) <= 25
        assert set(inst.answers) == {o.name for o in inst.outputs} == set(inst.check)
        assert all(o.name in inst.question for o in inst.outputs)
        assert sum(len(f.data) for f in inst.files) <= 300_000
        assert "## Data files" in render(inst.task_json(False), "analyst")
        tol = {o.name: o for o in inst.outputs}
        assert len(inst.variants) >= 4
        for vname, alt in inst.variants.items():
            assert re.fullmatch(r"[a-z0-9]+(-[a-zA-Z0-9+]+)*", vname), vname
            for k, v in alt.items():
                o = tol[k]
                if isinstance(v, str):
                    assert v != inst.answers[k]
                else:
                    assert abs(v - inst.answers[k]) > o.tolerance.allowance(inst.answers[k], o.unit), (vname, k)
        ids.add(inst.id)
    assert len(ids) == N


def test_question_states_definitions_not_settlement_cycles():
    for inst in insts():
        q = inst.question + json.dumps(inst.market) + json.dumps(inst.instrument)
        assert not re.search(r"T\s*\+\s*\d|Memorial|holiday|15c6|business day", q, re.IGNORECASE), q
        assert "regular way" in q


def executions(inst):
    text = next(f for f in inst.files if f.name == "executions.csv").data.decode()
    lines = text.splitlines()
    assert lines[0].startswith("# SYNTHETIC EXECUTIONS")  # labelled in the file itself
    return list(csv.DictReader(io.StringIO("\n".join(ln for ln in lines if not ln.startswith("#")))))


def test_blotter_spans_the_switch_with_all_three_asset_classes():
    for inst in insts():
        rows = executions(inst)
        assert "Settle Date" not in rows[0]
        days = {r["Trade Date"] for r in rows}
        assert {"05/23/2024", "05/24/2024", "05/28/2024"} <= days
        assert {r["Asset Class"] for r in rows} == {"UST", "CORP", "EQ"}
        assert all(r["Security ID"].startswith("SYN") for r in rows if r["Asset Class"] == "CORP")
        R = date.fromisoformat(inst.market["report_date"])
        assert next(f for f in inst.files if f.name == f"fedinvest_{R}.csv").data == T.raw(f"fedinvest_{R}.csv.gz")
        assert inst.answers["n_settling_2024_05_29"] >= 4  # the double settlement day
        assert "corp-equity-t+1-before-switch" in inst.variants and "memorial-day-ignored" in inst.variants


def test_fedinvest_files_are_the_published_csv():
    # The CSV FORMAT downloads (18 Dec 2026) match FinTekkers' cached parse row for row; spot values:
    # T 4 5/8 11/15/26 (91282CJK8) END OF DAY on 31 May 2024.
    rows = T.fedinvest(date(2024, 5, 31))
    assert len(rows) == 452 and len(T.fedinvest(date(2024, 5, 30))) == 450
    r = rows["91282CJK8"]
    assert r.coupon == 4.625 and r.maturity == date(2026, 11, 15)
    assert set(T.ref()["treasury"]) <= set(rows) and len(T.ref()["treasury"]) == 55


def sec(kind, **kw):
    return T.Sec("X", kind, "x", **kw)


@pytest.mark.parametrize("kind,trade,want", [
    # Nasdaq Equity Trader Alert 2024-29 (DTCC-coordinated): "May 29, 2024 will be the settlement date for
    # trades that occur on both May 24, 2024 and May 28, 2024"; SIFMA, "Ready for T+1: The Final Countdown".
    (T.CORP, date(2024, 5, 24), date(2024, 5, 29)),
    (T.EQ, date(2024, 5, 24), date(2024, 5, 29)),
    (T.CORP, date(2024, 5, 28), date(2024, 5, 29)),
    (T.EQ, date(2024, 5, 28), date(2024, 5, 29)),
    # T+2 over Memorial Day (27 May 2024) before the switch, T+1 after; Treasuries T+1 throughout.
    (T.CORP, date(2024, 5, 23), date(2024, 5, 28)),
    (T.CORP, date(2024, 5, 20), date(2024, 5, 22)),
    (T.CORP, date(2024, 5, 31), date(2024, 6, 3)),
    (T.UST, date(2024, 5, 24), date(2024, 5, 28)),
    (T.UST, date(2024, 5, 23), date(2024, 5, 24)),
])
def test_settlement_dates_across_the_switch(kind, trade, want):
    t = T.Trade("E1", trade, "BUY", sec(kind), 1, Fraction(100))
    assert T.settle_own(t) == want == T.settle_ql(t)


def test_variant_rules():
    def s(kind, d, rule):
        return T.settle_own(T.Trade("E1", d, "BUY", sec(kind), 1, Fraction(100)), rule)
    assert s(T.CORP, date(2024, 5, 24), "corp-equity-t+1-before-switch") == date(2024, 5, 28)
    assert s(T.CORP, date(2024, 5, 28), "corp-equity-t+2-after-switch") == date(2024, 5, 30)
    assert s(T.UST, date(2024, 5, 24), "memorial-day-ignored") == date(2024, 5, 27)
    assert s(T.UST, date(2024, 5, 24), "treasuries-t+2") == date(2024, 5, 29)


def test_positions_by_settlement_date():
    c, e = sec(T.CORP), T.Sec("Y", T.EQ, "y")
    trades = [T.Trade("1", date(2024, 5, 23), "BUY", c, 1_000_000, Fraction(100)),
              T.Trade("2", date(2024, 5, 24), "BUY", c, 500_000, Fraction(100)),
              T.Trade("3", date(2024, 5, 28), "SELL", c, 250_000, Fraction(100)),
              T.Trade("4", date(2024, 5, 24), "BUY", e, 300, Fraction(50))]
    assert T.positions_own(trades, date(2024, 5, 28), T.settle_own) == {"X": 1_000_000}
    assert T.positions_own(trades, date(2024, 5, 29), T.settle_own) == {"X": 1_250_000, "Y": 300}
    assert T.positions_sweep(trades, date(2024, 5, 28)) == {"X": 1_000_000, "Y": 0}


CORP_5_25 = T.Sec("SYNTEST01", T.CORP, "TEST 5 1/4 03/15/31", 5.25, date(2031, 3, 15), date(2021, 3, 15), "CORP_BOND")


def test_corporate_accrued_hand_anchor_30_360():
    # 30/360 US (MSRB Rule G-33(b)(i)(B)(1); SIFMA Standard Formulas): 15 Mar to 22 May 2024 is
    # 2 x 30 + 7 = 67 days of a 180-day period, so 1,000,000 x 5.25% / 2 x 67/180 = 9,770.833...
    want = Fraction(1_000_000) * Fraction(525, 10000) / 2 * Fraction(67, 180)
    assert abs(T.ql_accrued(CORP_5_25, date(2024, 5, 22), 1_000_000) - want) < Fraction(1, 10**6)
    assert abs(T.vs_accrued(CORP_5_25, date(2024, 5, 22), 1_000_000) - float(want)) < 1e-6


def test_fintekkers_settles_a_pre_switch_corporate_lot_t_plus_1():
    # Suspected FinTekkers gap (valuation-service engine/settlement.rs: CORP_BOND -> SIFMA T+1 whatever the
    # trade date). A corporate lot traded Mon 20 May 2024 settled T+2, on Wed 22 May; the service accrues
    # it from Tue 21 May. Valued 28 Jun 2024 at 99 (accrued 15,020.83): the right PROFIT_LOSS is
    # 1,005,020.83 - (985,000 + 9,770.83) = 10,250.00; the service gives 10,395.83 (one day's accrual
    # more, 145.83, too little cost). A lot traded on 21 May (settling 22 May at T+1) gives 10,250.00.
    base = {"product_type": "CORP_BOND", "coupon": 5.25, "frequency": 2, "day_count": "THIRTY_360_US",
            "issue_date": "2021-03-15", "maturity_date": "2031-03-15", "settlement": "2024-06-28",
            "clean_price": 99.0, "face": 1_000_000.0, "measures": ["PROFIT_LOSS"]}
    got = fk.measure(vs_lots({**base, "lots": [["2024-05-20", 1_000_000.0, 98.5]]}), "PROFIT_LOSS")
    right = fk.measure(vs_lots({**base, "lots": [["2024-05-21", 1_000_000.0, 98.5]]}), "PROFIT_LOSS")
    assert right == pytest.approx(10_250.00, abs=0.005)
    assert got == pytest.approx(10_395.83, abs=0.005)  # update when the service applies the T+2 era
    # the template records the same behaviour as its corp-equity-t+1-before-switch variant
    for inst in insts():
        assert "FinTekkers gap" in inst.sources[-1]
