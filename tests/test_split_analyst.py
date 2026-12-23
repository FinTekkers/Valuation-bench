"""Stock-split analyst template: schema, files, two-way agreement, distinct variants, the raw
prices and notices against their primary sources, hand anchors, and the FinTekkers gap.

valuation-service replies are replayed from tests/fixtures/split_analyst.json, so these tests run
offline. To refresh the fixtures after a template change:

    VB_FINTEKKERS=record .venv/bin/python -m pytest tests/test_split_analyst.py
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

from valuation_bench.core import REGISTRY, agree, generate, write_files
from valuation_bench.prompt import render
from valuation_bench.templates import split_analyst as S

ROOT = Path(__file__).resolve().parent.parent
VALIDATOR = Draft202012Validator(json.loads((ROOT / "schema" / "task.schema.json").read_text()))
FIXTURES = ROOT / "tests" / "fixtures" / "split_analyst.json"
NAME = "equities.stock-split-analyst"
SEED, N = 1, 6


@pytest.fixture(autouse=True)
def _replay(monkeypatch):
    monkeypatch.setenv("VB_FINTEKKERS_FIXTURES", str(FIXTURES))
    if os.environ.get("VB_FINTEKKERS") != "record":
        monkeypatch.setenv("VB_FINTEKKERS", "replay")


_insts: list = []


def insts():
    if not _insts:
        _insts.extend(generate(REGISTRY[NAME], SEED, i) for i in range(N))
    return _insts


def test_registered_at_level_4_in_equities():
    t = REGISTRY[NAME]
    assert t.area == "equities" and t.level == 4


def test_instances_are_valid_analyst_only_and_checked():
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
        assert len(inst.variants) >= 4, f"{inst.id}: too few variants"
        for vname, alt in inst.variants.items():
            assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", vname), vname
            for k, v in alt.items():
                o = tol[k]
                assert abs(v - inst.answers[k]) > o.tolerance.allowance(inst.answers[k], o.unit), (vname, k)


def test_seeds_cover_every_split_and_differ():
    insts_ = insts()
    assert {i.instrument["symbol"] for i in insts_} == set(S.SPLITS)
    assert len({json.dumps(i.answers, sort_keys=True) for i in insts_}) == N
    assert any("split-by-record-date" in i.variants for i in insts_)
    for i in insts_:
        if i.instrument["symbol"] == "GE":
            assert {"fractional-shares-kept", "cash-in-lieu-ignored", "fraction-cost-not-allocated"} <= set(i.variants)
            assert i.answers["cash_in_lieu"] > 0
        assert {"total-return-without-dividends", "dividend-per-pre-split-share"} <= set(i.variants)


def test_the_prompt_gives_away_neither_the_split_ratio_nor_its_dates():
    for inst in insts():
        sp = S.SPLITS[inst.instrument["symbol"]]
        task = inst.task_json(False)
        text = json.dumps({k: task[k] for k in ("instrument", "market", "question", "outputs")})
        text += " ".join(f.get("description", "") for f in task["files"])
        dates = {sp.ex, *([sp.record] if sp.record else []), *(d for dv in sp.divs for d in (dv.ex, dv.record, dv.pay))}
        for d in dates:
            assert d.isoformat() not in text, (inst.id, d)
        assert not re.search(r"split|\bratio\b|for-one|-for-|reverse|1:8|10:1|4:1", text, re.IGNORECASE), inst.id


def test_files_are_written_and_the_trade_file_reconciles(tmp_path):
    for inst in insts():
        write_files(tmp_path, inst)
        sp = S.SPLITS[inst.instrument["symbol"]]
        d = tmp_path / "files" / inst.id
        assert sorted(p.name for p in d.iterdir()) == sorted(f.name for f in inst.files)
        prices = {r["date"]: r for r in csv.DictReader(io.StringIO((d / f"{sp.symbol}_prices.csv").read_text()))}
        days = [date.fromisoformat(x) for x in prices]
        lines = (d / "statement.csv").read_text().splitlines()
        assert "SYNTHETIC" in lines[1] and "cash in lieu" in lines[2]
        rows = list(csv.DictReader(io.StringIO("\n".join(lines[4:]))))
        assert rows and all(r["Symbol"] == sp.symbol for r in rows)
        divs = [r for r in rows if r["Action"] == "Qualified Dividend"]
        assert divs and sum(Decimal(r["Amount"].strip("$").replace(",", "")) for r in divs) == Decimal(
            str(inst.answers["dividend_income"])).quantize(Decimal("0.01"))
        assert {r["Date"] for r in divs} <= {dv.pay.strftime("%m/%d/%Y") for dv in sp.divs}
        for r in rows:
            if r in divs:
                continue
            td = date(int(r["Date"][6:]), int(r["Date"][:2]), int(r["Date"][3:5]))
            sd = date(int(r["Settlement Date"][6:]), int(r["Settlement Date"][:2]), int(r["Settlement Date"][3:5]))
            qty = int(r["Quantity"].replace(",", ""))
            px = Decimal(r["Price"].strip("$").replace(",", ""))
            amt = Decimal(r["Amount"].replace("$", "").replace(",", ""))
            assert amt == qty * px * (1 if r["Action"] == "Sell" else -1)
            bar = prices[td.isoformat()]
            assert Decimal(bar["low"]) <= px <= Decimal(bar["high"])  # inside the day's traded range
            later = [x for x in days if x > td and x not in sp.bank_holidays]
            assert sd == later[sp.settle_lag - 1]  # T+1 from 28 May 2024, T+2 before


# ------------------------------------------------------------------ raw data vs primary sources

@pytest.mark.parametrize("symbol,day,close", [
    # Google Finance NVDA page archived 9 Jun 2024 (web.archive.org/web/20240609040444): "$1,208.88 ...
    # Closed: Jun 7", "Previous close $1,209.98"
    ("NVDA", date(2024, 6, 7), "1208.88"), ("NVDA", date(2024, 6, 6), "1209.98"),
    # Yahoo NVDA quote archived 12 Jun 2024: "120.91 ... At close: June 11"
    ("NVDA", date(2024, 6, 11), "120.91"),
    # Yahoo AAPL quote archived 29 Aug 2020: "499.23 ... At close", "Previous Close 500.04";
    # archived 2 Sep 2020: "Previous Close 129.04" (31 Aug, the first split-adjusted day)
    ("AAPL", date(2020, 8, 28), "499.23"), ("AAPL", date(2020, 8, 27), "500.04"),
    ("AAPL", date(2020, 8, 31), "129.04"),
    # Yahoo GE quote archived 2 Aug 2021: "12.95 ... At close", "Previous Close 13.29"
    ("GE", date(2021, 7, 30), "12.95"), ("GE", date(2021, 7, 29), "13.29"),
])
def test_as_traded_closes_match_archived_quote_pages(symbol, day, close):
    bar = {b.day: b for b in S.bars(symbol)}[day]
    assert bar.close == Decimal(close)


def test_every_reconstructed_price_is_a_whole_cent_and_inside_its_range():
    for sym in S.SPLITS:
        for b in S.bars(sym):  # as_traded raises if a price is not within 0.0001 of a cent
            assert b.low <= min(b.open, b.close) and max(b.open, b.close) <= b.high


@pytest.mark.parametrize("symbol,phrases", [
    ("NVDA", ["ten-for-one forward stock split", "close of market on Thursday, June 6, 2024",
              "nine additional shares", "split-adjusted basis at market open on Monday, June 10, 2024",
              "$0.01 per share on a post-Stock Split basis and will be paid on Friday, June 28, 2024"]),
    ("AAPL", ["four-for-one stock split", "record at the close of business on August 24, 2020",
              "three additional shares for every share held", "split-adjusted basis on August 31, 2020",
              "$0.82 per share", "payable on August 13, 2020", "close of business on August 10, 2020"]),
    ("GE", ["1-for-8 reverse stock split", "after the close of trading on July 30, 2021",
            "split-adjusted basis when the New York Stock Exchange opens on August 2, 2021",
            "every eight shares", "cash payment in lieu",
            ("on the trading day immediately preceding the date that the Reverse Stock Split Amendment becomes "
            "effective, as adjusted by the Reverse Stock Split ratio"),
            "$0.01 per share dividend", "payable July 26, 2021", "The ex-dividend date is June 25, 2021",
            "$0.08 per share dividend", "payable October 25, 2021"]),
])
def test_notices_quote_the_sec_filings_and_match_the_split_terms(symbol, phrases):
    text = S.notice_text(symbol)
    text = " ".join(text.split())
    assert "sec.gov/Archives/edgar/data/" in text
    for p in phrases:
        assert p in text, p
    sp = S.SPLITS[symbol]
    assert sp.ratio == {"NVDA": 10, "AAPL": 4, "GE": Fraction(1, 8)}[symbol]
    assert sp.ex == {"NVDA": date(2024, 6, 10), "AAPL": date(2020, 8, 31), "GE": date(2021, 8, 2)}[symbol]


# ------------------------------------------------------------------ hand anchors

def test_split_day_returns_from_the_published_closes():
    # NVDA: 1,208.88 on 7 Jun 2024 is 120.888 a post-split share; 121.79 on 10 Jun is +0.7461%.
    # AAPL: 499.23 on 28 Aug 2020 is 124.8075; 129.04 on 31 Aug is +3.3912% (Apple rose about 3.4% on
    # its first split-adjusted day). GE: 12.95 x 8 = 103.60; 100.60 is -2.8958%.
    for sym, d0, d1, want_adj, want_ret in [
        ("NVDA", date(2024, 6, 7), date(2024, 6, 10), 120.888, 0.746145),
        ("AAPL", date(2020, 8, 28), date(2020, 8, 31), 124.8075, 3.391222),
        ("GE", date(2021, 7, 30), date(2021, 8, 2), 103.60, -2.895753),
    ]:
        sp, by = S.SPLITS[sym], {b.day: b for b in S.bars(sym)}
        assert float(S.adjusted_close(sp, by[d0])) == pytest.approx(want_adj, abs=1e-9)
        ret = (S.adjusted_close(sp, by[d1]) / S.adjusted_close(sp, by[d0]) - 1) * 100
        assert float(ret) == pytest.approx(want_ret, abs=1e-6)


def _t(oid, d, side, q, px):
    return S.Trade(oid, d, d, side, q, Decimal(px))


def _by(sym):
    return {b.day: b for b in S.bars(sym)}


def test_worked_nvda_example_with_a_due_bill_lot_and_the_post_split_dividend():
    """Buy 100 at 1,000.00 (3 Jun 2024) and 50 at 1,208.88 on 7 Jun (after the 6 Jun record date,
    before the 10 Jun ex-date: a due-bill purchase that receives the split shares); 1,500 shares at
    the 10 Jun close earn the $0.01 dividend (ex and record 11 Jun, paid 28 Jun): 15.00. Sell 1,200
    post-split shares at 130.00 on 20 Jun. FIFO: 1,000 shares of lot 1 at 100.00 give 30,000.00 and
    200 of lot 2 at 120.888 give 1,822.40, realized 31,822.40; 300 shares stay open at 120.888."""
    sp, by, R = S.SPLITS["NVDA"], _by("NVDA"), date(2024, 7, 1)
    trades = [_t("A", date(2024, 6, 3), "BUY", 100, "1000.00"), _t("B", date(2024, 6, 7), "BUY", 50, "1208.88"),
              _t("C", date(2024, 6, 20), "SELL", 1200, "130.00")]
    book = S.run_book(sp, trades, by, R)
    assert book["realized"]["C"] == Fraction("31822.40") and book["change"] == 1350
    assert [(lot.oid, lot.qty, lot.price) for lot in book["lots"]] == [("B", 300, Fraction("120.888"))]
    assert [a for _, a in book["divs"]] == [Fraction("15.00")]
    chk = S.check_report(sp, trades, by, R, date(2024, 6, 3), date(2024, 6, 7), "B", "C")
    assert chk["realized_pnl_c"] == pytest.approx(31822.40, abs=1e-9)
    assert chk["dividend_income"] == pytest.approx(15.0, abs=1e-12)
    assert chk["avg_cost_restated"] == pytest.approx((100_000 + 60_444) / 1500, abs=1e-12)
    assert chk["shares_held"] == 300 and chk["basis_per_share_b"] == pytest.approx(120.888, abs=1e-12)
    # the record-date reading leaves lot B at 50 shares
    wrong = S.run_book(sp, trades, by, R, S.Rules(split_lot=lambda lot: lot.opened <= sp.record))
    assert wrong["change"] == 900


def test_worked_ge_reverse_split_with_cash_in_lieu():
    """Buy 803 GE at 13.00 (1 Jul 2021). 1-for-8: 100.375 new shares; 0.375 is paid in cash at the
    30 Jul close 12.95 x 8 = 103.60 (proxy basis (ii)): 38.85, against cost 0.375 x 104.00 = 39.00,
    a 0.15 loss. 100 shares stay at 104.00; selling 40 at 100.00 on 9 Aug realizes -160.00."""
    sp, by, R = S.SPLITS["GE"], _by("GE"), date(2021, 9, 1)
    trades = [_t("A", date(2021, 7, 1), "BUY", 803, "13.00"), _t("B", date(2021, 8, 9), "SELL", 40, "100.00")]
    book = S.run_book(sp, trades, by, R)
    assert book["cil_cash"] == Fraction("38.85") and book["cil_pnl"] == Fraction("-0.15")
    assert book["change"] == -703 and book["realized"]["B"] == -160
    assert [(lot.qty, lot.price) for lot in book["lots"]] == [(60, 104)]
    chk = S.check_report(sp, trades, by, R, date(2021, 7, 1), date(2021, 7, 1), "A", "B")
    assert chk["cash_in_lieu"] == pytest.approx(38.85, abs=1e-12)
    assert chk["realized_pnl_total"] == pytest.approx(-160.15, abs=1e-12)


def test_total_return_reinvests_the_dividend_at_the_pay_date_close():
    """AAPL 20 Jul 2020 to 28 Aug 2020 is all pre-split: price return = close ratio; the $0.82
    dividend (ex 7 Aug, paid 13 Aug) is reinvested at the 13 Aug close: TR = (1 + 0.82/P_13Aug) x
    P_28Aug / P_20Jul - 1."""
    sp, by = S.SPLITS["AAPL"], _by("AAPL")
    s, e, pay = date(2020, 7, 20), date(2020, 8, 28), date(2020, 8, 13)
    _, pr, tr = S.returns_adjusted(sp, by, s, e)
    p0, p1, pp = (Fraction(by[d].close) for d in (s, e, pay))
    assert pr == (p1 / p0 - 1) * 100
    assert tr == ((1 + Fraction("0.82") / pp) * p1 / p0 - 1) * 100


# ------------------------------------------------------------------ the FinTekkers gap

def test_fintekkers_values_a_lot_booked_before_the_split_at_its_booked_quantity():
    """valuation-service has no split model: 100 NVDA booked at 950.00 before the split and valued
    at a post-split close of 131.88 gives MARKET_VALUE 13,188 and a P&L of -81,812 with no
    warning; the same lot split-adjusted (1,000 at 95.00) gives 131,880 and +36,880."""
    req = {"symbol": "NVDA", "date": "2024-06-14", "price": "131.88", "measures": [S.MV, S.UCB]}
    booked_req = {**req, "quantity": "100", "avg_cost": "950.00"}
    adjusted_req = {**req, "quantity": "1000", "avg_cost": "95.00"}
    booked, adjusted = S.vs_equity(booked_req), S.vs_equity(adjusted_req)
    assert booked["measures"] == {S.MV: 13188.0, S.UCB: 950.0} and booked["warnings"] == []
    assert adjusted["measures"] == {S.MV: 131880.0, S.UCB: 95.0}
    assert S.unrealized_pnl(booked_req, booked) == -81812.0
    assert S.unrealized_pnl(adjusted_req, adjusted) == 36880.0
