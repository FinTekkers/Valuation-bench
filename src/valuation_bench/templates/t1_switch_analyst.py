"""The US T+2 -> T+1 switch (analyst track only, level 4): ``bonds.t1-switch-analyst``.

A broker-style execution blotter (synthetic trades, labelled so in the file) of US Treasuries,
US corporate bonds and a few US common stocks traded 20-31 May 2024, across the 28 May 2024
switch, with trades on Friday 24 May (before Memorial Day, Monday 27 May) and Tuesday 28 May;
the real FedInvest price file for the report date (30 or 31 May 2024) and a desk marks file for
the corporates (synthetic) and stocks. Report: sampled trades' settlement dates, how many trades
settle on 29 May, settlement-date positions at the close of 28 and 29 May for sampled
securities, the accrued interest paid on sampled bond purchases, the realized P&L of one
corporate round trip, and the market value of the settlement-date positions on the report date.

The rule (verified from primary sources, 18 Dec 2026):

- SEC Release 34-96930 (88 FR 13872, 6 Mar 2023) amended Exchange Act Rule 15c6-1(a) "to shorten
  the standard settlement cycle for most broker-dealer transactions from two business days after
  the trade date ('T+2') to one business day after the trade date ('T+1')"; compliance date
  28 May 2024 (SEC press release 2023-29). The rule covers "equities, corporate bonds, unit
  investment trusts ..." and excludes government and municipal securities (munis moved to T+1 on
  the same date under MSRB Rule G-12/G-15; SIFMA: on 28 May 2024 "the U.S. financial industry
  moved to T+1 settlement for equities, corporate bonds, and municipal bonds").
- US Treasuries already settled T+1 (SEC Chair Gensler, June 2024: "Treasuries, options, and
  mutual funds already largely settle in one day").
- Nasdaq/DTCC: "May 29, 2024 will be the settlement date for trades that occur on both May 24,
  2024 and May 28, 2024"; SIFMA: "Wednesday, May 29 will be a double settlement day, with trades
  from Friday settling T+2 and trades from Tuesday settling T+1." (28 May itself received the
  T+2 settlements of Thursday 23 May.)

So: Treasuries T+1; corporates and stocks T+2 for trade dates up to 24 May 2024 and T+1 from
28 May 2024; business days on the SIFMA (bonds) / NYSE (stocks) calendar, both closed on
27 May 2024. None of this is stated in the task (nor the day counts: act/act ICMA for
Treasuries, 30/360 US for corporates), only the report's definitions.

Raw sources (frozen gzipped in ``valuation_bench/data/t1switch``):

- TreasuryDirect FedInvest ``securityprice.csv`` (the page's CSV FORMAT download, as published)
  for 30 and 31 May 2024, fetched once on 18 Dec 2026; identical, row for row, to FinTekkers'
  cached parse in market-data-inputs ``fixtures/bond/fedinvest``.
- ``ref.json.gz``: for 55 candidate notes/bonds, product type and dated date from FinTekkers'
  ledger (SecurityService, read-only, 18 Dec 2026) and the FedInvest END OF DAY of every trade
  day (market-data-inputs fixtures, to price the synthetic trades near the market); the Yahoo
  Finance adjusted closes of 8 stocks for the trade days (market-data-inputs
  ``fixtures/equity/yahoo``). FinTekkers' ledger holds one corporate bond (issued 2025), so the
  corporates are synthetic and labelled so.

Ground truth (``answers``): settlement dates and positions from our own date rule (FinTekkers'
valuation-service settles every CORP_BOND / COMMON_STOCK lot T+1 whatever its trade date --
``engine/settlement.rs`` -- so it is right only for Treasuries and post-switch trades; the
suspected gap is recorded per instance as the ``corp-equity-t+1-before-switch`` variant, which
the service's own lot PROFIT_LOSS reproduces); accrued interest and market value from
valuation-service ACCRUED_INTEREST / MARKET_VALUE with the settlement date passed explicitly,
which it handles correctly. ``check``: QuantLib calendars (UnitedStates GovernmentBond / NYSE)
for the dates, QuantLib FixedRateBond accrued, exact fractions.
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import random
import string
from dataclasses import dataclass, replace
from datetime import date
from fractions import Fraction
from functools import cache
from pathlib import Path

import QuantLib as ql

from .. import fintekkers as fk
from ..core import DataFile, Disagreement, Instance, Output, Template, register
from .bonds import (
    Redraw,
    ab,
    add_business_days,
    coupon_dates,
    frac_str,
    iso,
    keep_distinct,
    qd,
    ql_bond,
    retrying,
)
from .bonds_hard import bond_holidays, vs_value
from .chained import vs_lots
from .desk_analyst import parse_fedinvest, price_text

AREA = "bonds"
NAME = "bonds.t1-switch-analyst"
VS = fk.SERVICE
DATA = Path(__file__).resolve().parents[1] / "data" / "t1switch"
SWITCH = date(2024, 5, 28)  # Rule 15c6-1 T+1 compliance date
LAST_T2 = date(2024, 5, 24)  # last trade date settling T+2
D28, D29 = date(2024, 5, 28), date(2024, 5, 29)
HOL = frozenset(bond_holidays(date(2024, 5, 1), date(2024, 7, 31)))  # 27 May, 19 Jun, 4 Jul
REPORT_DATES = (date(2024, 5, 30), date(2024, 5, 31))
MV, AI, PL = "MARKET_VALUE", "ACCRUED_INTEREST", "PROFIT_LOSS"
UST, CORP, EQ = "UST", "CORP", "EQ"
ISSUERS = [("NWIND", "Northwind Industrial Corp"), ("HRBV", "Harborview Utilities Inc"),
           ("COBR", "Cobalt Ridge Energy Co"), ("GRNP", "Granite Peak Telecom Inc"),
           ("SLVH", "Silverline Health Systems Inc"), ("BLWL", "Bluewater Logistics Co"),
           ("ASTF", "Aster Foods Holdings Inc"), ("KSTN", "Keystone Rail Corp")]


def raw(name: str) -> bytes:
    return gzip.decompress((DATA / name).read_bytes())


@cache
def ref() -> dict:
    return json.loads(raw("ref.json.gz"))


@cache
def fedinvest(R: date):
    return parse_fedinvest(raw(f"fedinvest_{R}.csv.gz"))


# ------------------------------------------------------------------ securities and trades

@dataclass(frozen=True)
class Sec:
    sid: str  # CUSIP, synthetic id, or ticker
    kind: str  # UST | CORP | EQ
    desc: str
    coupon: float = 0.0  # percent
    maturity: date | None = None
    issue: date | None = None
    product: str = ""  # valuation-service product type

    @property
    def dc(self) -> str:
        return "act/act-icma" if self.kind == UST else "30/360-us"


@dataclass(frozen=True)
class Trade:
    tid: str
    trade: date
    side: str  # BUY | SELL
    sec: Sec
    qty: int  # face (bonds) or shares
    price: Fraction  # clean per 100 (bonds) or per share

    @property
    def sign(self) -> int:
        return 1 if self.side == "BUY" else -1


# ------------------------------------------------------------------ settlement: answers and check

def settle_own(t: Trade, rule: str = "right") -> date:
    """Our rule: Treasuries T+1; corporates and stocks T+2 up to 24 May 2024, T+1 from 28 May,
    on the SIFMA/NYSE holidays (identical over these dates). ``rule`` names a wrong variant."""
    if t.sec.kind == UST:
        lag = 2 if rule == "treasuries-t+2" else 1
    elif rule == "corp-equity-t+1-before-switch":
        lag = 1
    elif rule == "corp-equity-t+2-after-switch":
        lag = 2
    else:
        lag = 2 if t.trade < SWITCH else 1
    return add_business_days(t.trade, lag, set() if rule == "memorial-day-ignored" else HOL)


QL_GOVT = ql.UnitedStates(ql.UnitedStates.GovernmentBond)
QL_NYSE = ql.UnitedStates(ql.UnitedStates.NYSE)


def settle_ql(t: Trade) -> date:
    """Check: QuantLib's US government-bond / NYSE calendars; the cycle by the compliance date."""
    cal = QL_NYSE if t.sec.kind == EQ else QL_GOVT
    cycle = 1 if t.sec.kind == UST or qd(t.trade) >= qd(SWITCH) else 2
    d = cal.advance(qd(t.trade), ql.Period(cycle, ql.Days))
    return date(d.year(), d.month(), d.dayOfMonth())


def positions_own(trades: list[Trade], on: date, settle) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in trades:
        if settle(t) <= on:
            out[t.sec.sid] = out.get(t.sec.sid, 0) + t.sign * t.qty
    return out


def positions_sweep(trades: list[Trade], on: date) -> dict[str, int]:
    """Check: a running balance over the settlement events in date order (QuantLib dates)."""
    events = sorted((settle_ql(t), t.sec.sid, t.sign * t.qty) for t in trades)
    bal: dict[str, int] = {t.sec.sid: 0 for t in trades}
    for d, sid, q in events:
        if d > on:
            break
        bal[sid] += q
    return bal


# ------------------------------------------------------------------ accrued and value

def vreq(s: Sec, settle: date, clean, face, measures) -> dict:
    return {"product_type": s.product, "coupon": s.coupon, "frequency": 2,
            "day_count": "ACT_ACT_ICMA" if s.kind == UST else "THIRTY_360_US",
            "issue_date": iso(s.issue), "maturity_date": iso(s.maturity), "settlement": iso(settle),
            "clean_price": float(clean), "face": float(face), "measures": list(measures)}


def vs_accrued(s: Sec, settle: date, face: int) -> float:
    return fk.measure(vs_value(vreq(s, settle, 100, face, [AI])), AI)


def ql_accrued(s: Sec, settle: date, face: int, dc: str | None = None) -> Fraction:
    b = ql_bond(s.coupon, s.maturity, settle, dc or s.dc)
    return Fraction(b.accruedAmount(qd(settle))) * face / 100


# ------------------------------------------------------------------ the book

@dataclass
class Book:
    R: date
    secs: dict[str, Sec]
    trades: list[Trade]
    marks: dict[str, Fraction]  # sid -> report-date price
    rt: tuple[Trade, Trade]  # the corporate round trip (buy, sell)
    s_settle: list[Trade]
    s_pos: list[str]
    s_accr: list[Trade]


def report_own(b: Book, rule: str = "right", *, accrued_at_trade=False, clean_pnl=False,
               trade_date_positions=False, corp_dc: str | None = None, check=False) -> dict:
    """The report. ``check``: QuantLib settlement and accrued, a running-balance position sweep.
    Answers use our date rule with valuation-service accrued and market value (``report_vs``)."""
    if check:
        def st(t):
            return settle_ql(t)
    else:
        def st(t):
            return settle_own(t, rule)

    def acc(s, d, face):
        return ql_accrued(s, d, face, corp_dc if s.kind == CORP else None)
    out: dict = {}
    for t in b.s_settle:
        out[f"settle_{t.tid.lower()}"] = iso(st(t))
    out["n_settling_2024_05_29"] = float(sum(st(t) == D29 for t in b.trades))
    for on in (D28, D29):
        if trade_date_positions:
            pos = positions_own(b.trades, on, lambda t: t.trade)
        elif check:
            pos = positions_sweep(b.trades, on)
        else:
            pos = positions_own(b.trades, on, st)
        for sid in b.s_pos:
            out[pos_name(sid, on)] = float(pos.get(sid, 0))
    for t in b.s_accr:
        out[f"accrued_{t.tid.lower()}"] = float(acc(t.sec, t.trade if accrued_at_trade else st(t), t.qty))
    buy, sell = b.rt
    carry = 0 if clean_pnl else (acc(sell.sec, sell.trade if accrued_at_trade else st(sell), sell.qty)
                                 - acc(buy.sec, buy.trade if accrued_at_trade else st(buy), buy.qty))
    out["realized_pnl_round_trip"] = float(buy.qty * (sell.price - buy.price) / 100 + carry)
    held = positions_sweep(b.trades, b.R) if check and rule == "right" else positions_own(b.trades, b.R, st)
    mv = Fraction(0)
    for sid, q in held.items():
        s = b.secs[sid]
        mv += q * b.marks[sid] if s.kind == EQ else q * b.marks[sid] / 100 + acc(s, b.R, q)
    out["market_value_settled"] = float(mv)
    return out


def report_vs(b: Book) -> tuple[dict, list[str]]:
    """Answers: our date rule; valuation-service ACCRUED_INTEREST at each trade's settlement date and
    MARKET_VALUE of each settled bond position at the report date (dates passed explicitly)."""
    out = {k: v for k, v in report_own(b).items()
           if k.startswith(("settle_", "n_settling", "position_"))}
    for t in b.s_accr:
        out[f"accrued_{t.tid.lower()}"] = vs_accrued(t.sec, settle_own(t), t.qty)
    buy, sell = b.rt
    out["realized_pnl_round_trip"] = (float(buy.qty * (sell.price - buy.price) / 100)
                                      + vs_accrued(sell.sec, settle_own(sell), sell.qty)
                                      - vs_accrued(buy.sec, settle_own(buy), buy.qty))
    mv = 0.0
    for sid, q in positions_own(b.trades, b.R, settle_own).items():
        s = b.secs[sid]
        if s.kind == EQ:
            mv += float(q * b.marks[sid])
        elif q:
            mv += fk.measure(vs_value(vreq(s, b.R, b.marks[sid], q, [MV])), MV)
    out["market_value_settled"] = mv
    return out, [f"{AI} per sampled trade and per round-trip leg at its settlement date",
                 f"{MV} per settled bond position at {b.R}"]


def fk_lot_pnl(b: Book) -> float:
    """valuation-service PROFIT_LOSS of the round trip's lot valued at the sale (price, settlement):
    the service settles the lot from its trade date on the product's fixed lag (T+1)."""
    buy, sell = b.rt
    req = {**vreq(buy.sec, settle_own(sell), sell.price, buy.qty, [PL]),
           "lots": [[iso(buy.trade), float(buy.qty), float(buy.price)]]}
    return fk.measure(vs_lots(req), PL)


def pos_name(sid: str, on: date) -> str:
    return f"position_{sid.lower()}_{on.strftime('%Y_%m_%d')}"


# ------------------------------------------------------------------ drawing

def trade_days(R: date) -> list[date]:
    return [date.fromisoformat(d) for d in ref()["days"] if date.fromisoformat(d) <= R]


def coupon_clear(maturity: date) -> bool:
    """No coupon date from 16 May to 10 Jun 2024: every trade settles in one coupon period."""
    return not any(date(2024, 5, 16) <= d <= date(2024, 6, 10)
                   for d in coupon_dates(maturity, 2, date(2024, 5, 1)))


def draw_treasuries(rng: random.Random, R: date, n: int) -> list[Sec]:
    rows = fedinvest(R)
    out = []
    for c in rng.sample(sorted(ref()["treasury"]), n):
        kind, dated = ref()["treasury"][c]
        r = rows[c]
        out.append(Sec(c, UST, f"T {frac_str(r.coupon)} {r.maturity.strftime('%m/%d/%y')}", r.coupon,
                       r.maturity, date.fromisoformat(dated), kind))
    return out


def synthetic_id(rng: random.Random) -> str:
    return "SYN" + "".join(rng.choice(string.ascii_uppercase + string.digits) for _ in range(6))


def draw_corporates(rng: random.Random, n: int) -> list[Sec]:
    out = []
    for tick, _ in rng.sample(ISSUERS, n):
        while True:
            m = date(rng.randint(2027, 2034), rng.randint(1, 12), rng.choice([1, 15]))
            if coupon_clear(m):
                break
        cpn = rng.randint(24, 56) / 8
        issue = date(m.year - rng.choice([5, 7, 10]), m.month, m.day)
        if issue > date(2023, 11, 1):
            issue = date(m.year - 10, m.month, m.day)
        out.append(Sec(synthetic_id(rng), CORP, f"{tick} {frac_str(cpn)} {m.strftime('%m/%d/%y')}", cpn, m,
                       issue, "CORP_BOND"))
    return out


def build(rng: random.Random, iid: str) -> Instance:
    R = rng.choice(REPORT_DATES)
    days = trade_days(R)
    T1, T2, T3 = draw_treasuries(rng, R, 3)
    C1, C2, C3 = draw_corporates(rng, 3)
    S1, S2 = (Sec(x, EQ, x) for x in rng.sample(sorted(ref()["stocks"]), 2))
    secs = {s.sid: s for s in (T1, T2, T3, C1, C2, C3, S1, S2)}
    walk = {s.sid: Fraction(rng.randint(93 * 8, 104 * 8), 8) for s in (C1, C2, C3)}
    cpx: dict[tuple[str, date], Fraction] = {}
    for sid, start in walk.items():
        p = start
        for d in ref()["days"]:
            p += Fraction(rng.randint(-40, 40), 1000)
            cpx[(sid, date.fromisoformat(d))] = p

    def price(s: Sec, d: date) -> Fraction:
        if s.kind == UST:
            eod = Fraction(ref()["eod"][s.sid][iso(d)])
            return Fraction(round(eod * 256) + rng.randint(-2, 2), 256)
        if s.kind == CORP:
            return cpx[(s.sid, d)] + Fraction(rng.randint(-60, 60), 1000)
        return Fraction(round(Fraction(ref()["stocks"][s.sid][iso(d)]) * 100) + rng.randint(-25, 25), 100)

    def face(lo, hi, step):
        return rng.randint(lo // step, hi // step) * step

    d = {k: date(2024, 5, k) for k in (20, 21, 22, 23, 24, 28, 29, 30, 31)}
    rt_buy_day = d[rng.choice([20, 21, 22])]
    rt_sell_day = d[rng.choice([28, 29])]
    f_rt = face(500_000, 3_000_000, 250_000)
    q_s1 = face(1_000, 8_000, 100)
    q_t1 = face(2_000_000, 10_000_000, 500_000)
    plan = [
        (rt_buy_day, "BUY", C1, f_rt), (rt_sell_day, "SELL", C1, f_rt),
        (d[23], "BUY", C2, face(500_000, 3_000_000, 250_000)), (d[28], "BUY", C2, face(250_000, 2_000_000, 250_000)),
        (d[24], "BUY", C3, face(1_000_000, 4_000_000, 250_000)),
        (d[24], "BUY", S1, q_s1), (d[28], "SELL", S1, face(100, q_s1 - 100, 100)),
        (d[rng.choice([22, 23])], "BUY", S2, face(500, 6_000, 100)), (R, "BUY", S2, face(500, 4_000, 100)),
        (d[24], "BUY", T1, q_t1), (d[28], "SELL", T1, face(500_000, q_t1 - 500_000, 500_000)),
        (d[rng.choice([21, 22])], "BUY", T2, face(1_000_000, 8_000_000, 500_000)),
        (d[29], "BUY", T2, face(1_000_000, 5_000_000, 500_000)),
        (R, "BUY", T3, face(1_000_000, 6_000_000, 500_000)),
    ]
    c3_sell = days[-2]  # the day before the report date: settled by it only at T+1
    plan.append((c3_sell, "SELL", C3, None))
    extra = rng.choice([C1, C2, S1, S2, T3])
    plan.append((d[rng.choice([20, 21, 22, 23])], "BUY", extra if extra is not C1 else C2,
                 face(100, 3_000, 100) if extra.kind == EQ else face(500_000, 2_000_000, 250_000)))
    n0 = rng.randint(520_000, 590_000)
    trades = []
    for k, (td, side, s, q) in enumerate(sorted(plan, key=lambda x: (x[0], rng.random()))):
        trades.append(Trade(f"E{n0 + 3 * k + rng.randint(0, 2)}", td, side, s, q or 0, price(s, td)))
    c3_bought = next(t.qty for t in trades if t.sec is C3 and t.side == "BUY")
    trades = [replace(t, qty=face(250_000, c3_bought - 250_000, 250_000)) if t.sec is C3 and t.side == "SELL"
              else t for t in trades]
    if len({t.tid for t in trades}) != len(trades):
        raise Redraw("duplicate trade id")
    # no settled position goes short on any day (sales settle after the purchases they deliver)
    for on in days + [date(2024, 6, 3)]:
        if any(q < 0 for q in positions_own(trades, on, settle_own).values()):
            raise Redraw("a settlement-date position goes short")
    marks = {}
    rows = fedinvest(R)
    for s in secs.values():
        if s.kind == UST:
            marks[s.sid] = Fraction(rows[s.sid].eod)
        elif s.kind == CORP:
            marks[s.sid] = cpx[(s.sid, R)]
        else:
            marks[s.sid] = Fraction(round(Fraction(ref()["stocks"][s.sid][iso(R)]) * 100), 100)
    rt = (next(t for t in trades if t.sec is C1 and t.side == "BUY"),
          next(t for t in trades if t.sec is C1 and t.side == "SELL"))

    def one(pred):
        return rng.choice([t for t in trades if pred(t)])
    s_settle = [one(lambda t: t.sec is C2 and t.trade == d[23]),
                one(lambda t: t.trade == d[24] and t.sec.kind != UST),
                one(lambda t: t.trade == d[24] and t.sec.kind == UST),
                one(lambda t: t.trade == d[28] and t.sec.kind != UST)]
    s_settle.append(rng.choice([t for t in trades if t not in s_settle]))
    s_pos = rng.sample([C2.sid, C3.sid, S1.sid, T1.sid, C1.sid], 3)
    bonds = [t for t in trades if t.sec.kind != EQ and t.side == "BUY"]
    s_accr = [one(lambda t: t.sec is C2 and t.trade == d[23]), one(lambda t: t.sec is C3 and t.side == "BUY"),
              one(lambda t: t.sec is T1 and t.side == "BUY")]
    s_accr.append(rng.choice([t for t in bonds if t not in s_accr]))
    book = Book(R, secs, trades, marks, rt, s_settle, s_pos, s_accr)

    answers, routes = report_vs(book)
    check = report_own(book, check=True)
    variants = {v: report_own(book, v) for v in ("corp-equity-t+1-before-switch", "corp-equity-t+2-after-switch",
                                                 "memorial-day-ignored", "treasuries-t+2")}
    variants["trade-date-positions"] = {k: v for k, v in report_own(book, trade_date_positions=True).items()
                                        if k.startswith("position_")}
    variants["accrued-at-trade-date"] = report_own(book, accrued_at_trade=True)
    variants["clean-pnl"] = {"realized_pnl_round_trip": report_own(book, clean_pnl=True)["realized_pnl_round_trip"]}
    variants["corp-act-act-daycount"] = report_own(book, corp_dc="act/act-icma")
    fk_pl = fk_lot_pnl(book)
    money = ab(0.01)
    outputs = [
        *[Output(f"settle_{t.tid.lower()}", "date", ab(0.5), f"settlement date of trade {t.tid}")
          for t in s_settle],
        Output("n_settling_2024_05_29", "count", ab(0.5), "number of blotter trades settling on 29 May 2024"),
        *[Output(pos_name(sid, on), "face" if secs[sid].kind != EQ else "shares", ab(0.5),
                 f"settlement-date position in {sid} at the close of {on}") for on in (D28, D29) for sid in s_pos],
        *[Output(f"accrued_{t.tid.lower()}", "USD", money, f"accrued interest paid on purchase {t.tid}")
          for t in s_accr],
        Output("realized_pnl_round_trip", "USD", money,
               f"realized P&L of the round trip in {rt[0].sec.sid} (trades {rt[0].tid} and {rt[1].tid})"),
        Output("market_value_settled", "USD", ab(0.5), f"market value of the settlement-date positions on {R}"),
    ]
    names = [o.name for o in outputs]
    if len(set(names)) != len(names):
        raise Redraw("a sampled output repeats")
    answers = {k: answers[k] for k in names}
    check = {k: check[k] for k in names}
    variants = {v: {k: x for k, x in alt.items() if k in answers} for v, alt in variants.items()}
    if abs(fk_pl - variants["corp-equity-t+1-before-switch"]["realized_pnl_round_trip"]) > 0.01:
        # The service should still show the VS-224 gap (T+1 before the switch); a draw where it
        # matches neither that nor anything we can explain is rejected and redrawn, never shipped.
        raise Disagreement(f"valuation-service lot P&L {fk_pl} doesn't match the T+1-before-switch variant")
    files = [DataFile("executions.csv", blotter_csv(book, rng),
                      "broker execution blotter export (synthetic trades; header lines start with #)"),
             DataFile(f"fedinvest_{R}.csv", raw(f"fedinvest_{R}.csv.gz"),
                      f"TreasuryDirect FedInvest security prices for {R} (CSV FORMAT download, as published)"),
             DataFile(f"marks_{R}.csv", marks_csv(book), f"desk marks for corporate bonds and stocks on {R}")]
    question = (
        f"You run middle-office reporting for a US securities account. From executions.csv (every execution "
        f"since the account opened on 20 May 2024, flat before then) and the price files for {R}, produce the "
        "account's settlement report. Every trade settles regular way (no special settlement terms were "
        "agreed). Definitions: a settlement-date position at the close "
        "of a day is the sum of the signed quantities (face for bonds, shares for stocks) of the trades settled "
        "on or before that day. Accrued interest paid on a purchase is the accrued interest the buyer pays the "
        "seller for the trade's face at settlement, in USD. The round trip's realized P&L = (sale clean proceeds "
        "+ accrued interest received) - (purchase clean cost + accrued interest paid). The market value of the "
        f"settlement-date positions on {R} uses each position at the close of {R}: Treasuries at the FedInvest "
        "END OF DAY price, corporate bonds and stocks at the marks file, bonds at face x (clean price + accrued "
        f"interest to {R}) / 100, stocks at shares x price. Give: " + ", ".join(names) + ".")
    return Instance(
        iid, AREA, 4, NAME,
        instrument={"account": "US cash securities account: US Treasury notes/bonds, US corporate bonds, US common "
                               "stocks", "files": [f.name for f in files]},
        market={"report_date": iso(R), "pricing": f"FedInvest END OF DAY on {R}; marks file for the rest"},
        question=question, outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[(f"answers: settlement dates and positions by our rule (Treasuries T+1; corporates and stocks T+2 "
                  f"for trade dates to {LAST_T2}, T+1 from {SWITCH} under amended Rule 15c6-1; SIFMA holidays); "
                  f"{VS}: " + "; ".join(routes)),
                 ("check: QuantLib UnitedStates GovernmentBond/NYSE calendars, QuantLib FixedRateBond accrued "
                  "(ActualActual ISMA / Thirty360 USA), exact-fraction running balances"),
                 (f"FinTekkers gap: {VS} {PL} with the round trip's lot = {fk_pl:.2f} (lot settled T+1 from its "
                  "trade date, valuation-service engine/settlement.rs), the corp-equity-t+1-before-switch "
                  "variant")],
        tracks=["analyst"], files=files,
    )


# ------------------------------------------------------------------ files

def blotter_csv(b: Book, rng: random.Random) -> str:
    acct = f"MO-{rng.randint(1000, 9999)}"
    lines = [("# SYNTHETIC EXECUTIONS generated for Valuation Bench: not real trades. Treasury prices are set "
              "near the FedInvest END OF DAY price of the trade date,"),
             ("# stock prices near the day's (adjusted) close; the corporate bonds (ids starting SYN) and their "
              "prices are invented."),
             f"# Execution blotter export, account {acct}, run {b.R.strftime('%m/%d/%Y')} 19:10 ET"]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["Exec ID", "Trade Date", "Exec Time", "Side", "Asset Class", "Security ID", "Description",
                "Quantity", "Price", "Counterparty"])
    dealers = ["DLR-BARC", "DLR-JPM", "DLR-CITI", "DLR-GS", "DLR-MS", "DLR-WFS", "DLR-RBC", "DLR-BOFA"]
    for t in sorted(b.trades, key=lambda t: t.tid):
        if t.sec.kind == UST:
            px = price_text(t.price, rng)
        elif t.sec.kind == CORP:
            px = f"{float(t.price):.3f}"
        else:
            px = f"{float(t.price):.2f}"
        tm = f"{rng.randint(9, 15):02d}:{rng.randint(0, 59):02d}:{rng.randint(0, 59):02d}"
        w.writerow([t.tid, t.trade.strftime("%m/%d/%Y"), tm, t.side, t.sec.kind, t.sec.sid, t.sec.desc,
                    f"{t.qty:,}", px, rng.choice(dealers) if t.sec.kind != EQ else "XNYS/ALGO"])
    return "\n".join(lines) + "\n" + buf.getvalue()


def marks_csv(b: Book) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["Security ID", "Description", "Asset Class", "Mark", "Source"])
    for s in sorted(b.secs.values(), key=lambda s: (s.kind, s.sid)):
        if s.kind == CORP:
            w.writerow([s.sid, s.desc, s.kind, f"{float(b.marks[s.sid]):.3f}", "SYNTHETIC desk mark (clean)"])
        elif s.kind == EQ:
            w.writerow([s.sid, s.desc, s.kind, f"{float(b.marks[s.sid]):.2f}",
                        "Yahoo Finance adjusted close (FinTekkers market-data-inputs cache)"])
    return f"# Desk marks for {b.R}; Treasuries are priced from the FedInvest file\n" + buf.getvalue()


TEMPLATES = [register(Template(NAME, AREA, 4, retrying(build),
                               "execution blotter across the 28 May 2024 T+1 switch -> settlement dates, "
                               "positions, accrued, realized P&L"))]
