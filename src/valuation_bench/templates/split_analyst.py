"""Stock-split analyst template (analyst track only, level 4): a rule changes at a date.

``equities.stock-split-analyst``: an account's statement export (synthetic trades, labelled so in
the file, each price inside that day's real traded range; the issuer's real cash dividends booked
as the broker would) with buys before a real stock split and sales after it, the stock's real
as-traded (unadjusted) daily prices, and the issuer's published notices. The question names
neither the split, its ratio nor its date: the model must find them in the notices. Report on the
share basis in force on the report date: shares held, the split's share change, each open lot's
cost per share and the partly sold lot's open shares, the average cost on a date before the split
restated, cost basis, market value, unrealized P&L, realized P&L of one sale and in total, dividend
income, for GE the cash in lieu of the fractional share and its P&L, and the price and total return
over a window that spans the split.

The issuer documents (verified against the primary sources, quoted verbatim in
``data/split/notices.json``):

- NVIDIA ten-for-one forward split. Form 8-K, 22 May 2024, Item 8.01: "each record holder of
  common stock as of the close of market on Thursday, June 6, 2024 will receive nine additional
  shares of common stock, to be distributed after the close of market on Friday, June 7, 2024.
  Trading is expected to commence on a split-adjusted basis at market open on Monday, June 10,
  2024." Same paragraph: dividend "equivalent to $0.01 per share on a post-Stock Split basis and
  will be paid on Friday, June 28, 2024, to all shareholders of record on Tuesday, June 11, 2024"
  (ex-date 11 Jun: under T+1 the ex-date is the record date).
- Apple four-for-one split. Press release 30 Jul 2020 (8-K Ex. 99.1): "Each Apple shareholder of
  record at the close of business on August 24, 2020 will receive three additional shares for
  every share held on the record date, and trading will begin on a split-adjusted basis on
  August 31, 2020." Same release: "a cash dividend of $0.82 per share ... payable on August 13,
  2020 to shareholders of record as of the close of business on August 10, 2020" (ex-date 7 Aug,
  one business day before the record date under T+2).
- GE one-for-eight reverse split. Press releases 18 Jun and 30 Jul 2021 (8-K Ex. 99.1): amendment
  filed "after the close of trading on July 30, 2021", trading split-adjusted "when the New York
  Stock Exchange opens on August 2, 2021", "every eight shares ... combined into one share", "No
  fractional shares were issued ... will receive a cash payment in lieu". The 2021 proxy (DEF 14A,
  "FRACTIONAL SHARES") gives the two possible cash-in-lieu bases: (i) a pro-rata share of the
  transfer agent's sale proceeds or (ii) "the closing price ... on the trading day immediately
  preceding the date that the Reverse Stock Split Amendment becomes effective, as adjusted by the
  Reverse Stock Split ratio, multiplied by the applicable fraction of a share". Which one GE used
  is not published in these documents, so the (synthetic) statement header states, as the
  broker's data, that the account was paid on basis (ii) and that the fraction's cost comes from
  the most recently acquired lot. GE dividends (ge.com releases, archived): $0.01 declared
  18 Jun 2021, ex 25 Jun, record 28 Jun, payable 26 Jul; $0.08 declared 10 Sep, ex 24 Sep, record
  27 Sep, payable 25 Oct 2021.

The conventions left implicit (level 4): a split applies to every share held at the ex-date, the
first split-adjusted trading day; for a forward split of 25% or more the ex-date follows the
distribution date (FINRA Rule 11140(b)(1)), so shares bought after the record date but before the
ex-date carry a due bill and receive the split shares (variant ``split-by-record-date``). A cash
dividend is paid on the shares held at the close before its ex-date, per share on the share basis
in force then. Returns across the split use split-adjusted closes.

Raw prices (frozen gzipped in ``valuation_bench/data/split``): Yahoo Finance chart API
(``query1.finance.yahoo.com/v8/finance/chart/<SYM>``, fetched once on 18 Dec 2026). Its open,
high, low and close are split-adjusted, not dividend-adjusted; the template multiplies back every
split dated after each day (NVDA 10:1 from 10 Jun 2024; AAPL 4:1 from 31 Aug 2020; GE 1:8 from
2 Aug 2021 and the factors Yahoo applies for GE's later spin-offs, 1281:1000 on 4 Jan 2023 and
1253:1000 on 2 Apr 2024) and rounds to the cent. Every reconstructed price lands within 0.0001 of
a whole cent, and archived quote pages agree: NVDA 7 Jun 2024 close $1,208.88 (Google Finance,
web.archive.org 9 Jun 2024), 11 Jun 120.91 (Yahoo, archived 12 Jun 2024); AAPL 28 Aug 2020 499.23
and 31 Aug 129.04 (Yahoo, archived 29 Aug and 2 Sep 2020); GE 30 Jul 2021 12.95, 29 Jul 13.29
(Yahoo, archived 2 Aug 2021). FinTekkers' price DB cannot supply these windows: it holds NVDA and
AAPL closes only from 13 Oct 2025, Yahoo-adjusted (``auto_adjust=True``, LM-493/LM-558).

Ground truth: FinTekkers has no split model. ledger-models has no corporate-action message and
no SPLIT or DIVIDEND transaction type; ledger-service builds lots from BUY/SELL only;
valuation-service values an equity as quantity x price with UNADJUSTED_COST_BASIS =
ADJUSTED_COST_BASIS = the caller's average cost (LM-536) and EquityInput carries no lots. A lot
booked before the split is valued after it at its pre-split quantity and price with no warning
(e.g. 100 NVDA at 950 against a 131.88 close: MARKET_VALUE 13,188, so a P&L of -81,812). So
``answers`` applies the split with our own event engine (post-split units, exact fractions) and
takes MARKET_VALUE from valuation-service for the split-adjusted position (quantity and average
cost already adjusted) and unrealized P&L as that value less the cost; ``check`` works in as-booked (pre-split) units,
converts post-split rows back by the ratio, prices the fractional share in old shares at the old
close, counts dividend shares from the trade rows, and gets the returns by simulating an actual
holding of one as-traded share (split shares received, dividends bought back at the pay-date
close) and by chaining daily close ratios.

Stated: the report definitions (FIFO, cost = trade price x shares with no fees, realized P&L
includes the cash in lieu, P&L excludes dividends, total return reinvests each dividend at the
pay-date close, figures on the report date's share basis) and, as broker data, the cash-in-lieu
basis and lot. Unstated: that a split happened, its ratio and dates, how and from when it applies.
"""
from __future__ import annotations

import gzip
import itertools
import json
import math
import random
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from functools import cache
from pathlib import Path
from zoneinfo import ZoneInfo

from .. import fintekkers as fk
from ..core import DataFile, Instance, Output, Template, register
from .bonds import Redraw, ab, bp, keep_distinct, retrying

AREA = "equities"
NAME = "equities.stock-split-analyst"
VS = fk.SERVICE
DATA = Path(__file__).resolve().parents[1] / "data" / "split"
NY = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class Div:
    ex: date
    record: date
    pay: date
    amount: Fraction  # per share, as declared (on the share basis in force at the ex-date)


@dataclass(frozen=True)
class Split:
    symbol: str
    issuer: str  # as a broker describes it
    ratio: Fraction  # new shares per old share (1/8 for a 1-for-8 reverse split)
    ex: date  # first split-adjusted trading day
    record: date | None  # record date, if the notice gives one
    later: Fraction  # product of the splits Yahoo applies after this one
    settle_lag: int  # regular-way settlement, business days
    bank_holidays: tuple[date, ...]  # NYSE open, DTC closed (no settlement)
    lot_unit: int  # every lot is a multiple of this many shares
    lot_range: tuple[int, int]  # lot size in lot_units
    divs: tuple[Div, ...] = field(default=())
    first_lot: tuple[int, int] = (24, 33)  # trading days before the ex-date
    start_back: tuple[int, int] = (5, 30)  # return window start, trading days before the ex-date


SPLITS = {
    "NVDA": Split("NVDA", "NVIDIA CORP", Fraction(10), date(2024, 6, 10), date(2024, 6, 6), Fraction(1),
                  1, (), 1, (12, 160),
                  (Div(date(2024, 6, 11), date(2024, 6, 11), date(2024, 6, 28), Fraction("0.01")),)),
    "AAPL": Split("AAPL", "APPLE INC", Fraction(4), date(2020, 8, 31), date(2020, 8, 24), Fraction(1),
                  2, (date(2020, 10, 12), date(2020, 11, 11)), 1, (25, 300),
                  (Div(date(2020, 8, 7), date(2020, 8, 10), date(2020, 8, 13), Fraction("0.82")),),
                  first_lot=(24, 33), start_back=(17, 30)),
    "GE": Split("GE", "GENERAL ELECTRIC CO", Fraction(1, 8), date(2021, 8, 2), None,
                Fraction(1281, 1000) * Fraction(1253, 1000), 2, (date(2021, 10, 11),), 1, (400, 5600),
                (Div(date(2021, 6, 25), date(2021, 6, 28), date(2021, 7, 26), Fraction("0.01")),
                 Div(date(2021, 9, 24), date(2021, 9, 27), date(2021, 10, 25), Fraction("0.08"))),
                first_lot=(26, 38), start_back=(27, 45)),
}
CENT = Decimal("0.01")


# ------------------------------------------------------------------ raw data

@dataclass(frozen=True)
class Bar:
    day: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


def as_traded(sp: Split, day: date, adjusted: float) -> Decimal:
    """Yahoo's split-adjusted price back to the as-traded price (to the cent)."""
    x = Fraction(adjusted) * sp.later * (sp.ratio if day < sp.ex else 1)
    cents = Decimal(round(x * 100)) / 100
    if abs(x - Fraction(cents)) > Fraction(1, 10000):
        raise ValueError(f"{sp.symbol} {day}: {float(x)} is not a whole-cent price")
    return cents.quantize(CENT)


@cache
def bars(symbol: str) -> tuple[Bar, ...]:
    sp = SPLITS[symbol]
    res = json.loads(gzip.decompress((DATA / f"yahoo_chart_{symbol}.json.gz").read_bytes()))["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    out = []
    for i, t in enumerate(res["timestamp"]):
        d = datetime.fromtimestamp(t, NY).date()
        out.append(Bar(d, *(as_traded(sp, d, q[k][i]) for k in ("open", "high", "low", "close"))))
    return tuple(out)


@cache
def notices() -> dict:
    return json.loads((DATA / "notices.json").read_text())


def notice_text(symbol: str) -> str:
    docs = [f"{n['title']}\nSource: {n['source']}\n\n{n['text']}" for n in notices()[symbol]]
    return ("\n\n" + "-" * 72 + "\n\n").join(docs) + "\n"


def prices_csv(bs: list[Bar]) -> str:
    rows = ["date,open,high,low,close"]
    rows += [f"{b.day.isoformat()},{b.open},{b.high},{b.low},{b.close}" for b in bs]
    return "\n".join(rows) + "\n"


# ------------------------------------------------------------------ trades

@dataclass(frozen=True)
class Trade:
    oid: str
    trade: date
    settle: date
    side: str  # BUY | SELL
    qty: int  # shares as traded on the trade date
    price: Decimal  # per share, as traded


def money(x) -> str:
    if isinstance(x, Fraction):
        x = Decimal(x.numerator) / Decimal(x.denominator)
    x = Decimal(x).quantize(CENT, rounding=ROUND_HALF_UP)
    s = f"${abs(x):,.2f}"
    return "-" + s if x < 0 else s


HEADER_POLICY = ('"Corporate actions: share adjustments are not listed in this export. Where an issuer pays cash '
                 'in lieu of fractional shares, this account was paid on the basis of the issuer\'s closing price '
                 'on the trading day before the change took effect, adjusted by the ratio (basis (ii) of the '
                 'issuer\'s proxy statement), and the fractional share was taken from the most recently acquired '
                 'lot."')


def trades_csv(sp: Split, trades: list[Trade], dividends: list[tuple[Div, Fraction]], account: str,
               R: date) -> str:
    """A broker activity export: preamble, quoted fields, newest first, $ amounts."""
    lines = [f'"Transactions for account {account} as of {R.strftime("%m/%d/%Y")}"',
             ('"SYNTHETIC trades generated for a benchmark; each trade price lies within that day\'s traded '
              'range. Dividends are the issuer\'s, paid on the shares the account held."'),
             HEADER_POLICY,
             "",
             ('"Date","Settlement Date","Order ID","Action","Symbol","Description","Quantity","Price",'
              '"Fees & Comm","Amount"')]
    rows = []
    for t in trades:
        amt = t.qty * t.price * (-1 if t.side == "BUY" else 1)
        rows.append((t.trade, t.oid, [t.trade.strftime("%m/%d/%Y"), t.settle.strftime("%m/%d/%Y"), t.oid,
                                      t.side.title(), sp.symbol, sp.issuer, f"{t.qty:,}", money(t.price),
                                      "$0.00", money(amt)]))
    for dv, amount in dividends:
        rows.append((dv.pay, "", [dv.pay.strftime("%m/%d/%Y"), "", "", "Qualified Dividend", sp.symbol,
                                  sp.issuer, "", "", "", money(amount)]))
    for _, _, f in sorted(rows, key=lambda r: (r[0], r[1]), reverse=True):
        lines.append(",".join(f'"{x}"' for x in f))
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ the event engine (answers)

@dataclass
class Lot:
    oid: str
    opened: date
    qty: Fraction
    price: Fraction  # cost per share


@dataclass(frozen=True)
class Rules:
    """How the split and dividends are applied; the defaults are right, the rest are variants."""

    qmul: Fraction | None = None  # shares x this at the ex-date (default: the ratio)
    pdiv: Fraction | None = None  # cost per share / this (default: the ratio)
    split_lot: object = None  # which lots split (default: all)
    cil: str = "lifo"  # lifo | keep | ignore | nocost | postclose
    div_mult_post: Fraction = Fraction(1)  # x on dividends declared after the split
    ret_factor: Fraction | None = None  # restate pre-split closes by this (default: the ratio)
    div_unrestated: bool = False  # total return: dividends per share not restated across the split
    reinvest: str = "pay"  # pay | ex | none


def run_book(sp: Split, trades: list[Trade], closes: dict[date, Bar], R: date, rules: Rules = Rules()) -> dict:
    """FIFO lots on the post-split share basis, event by event: on a date, the split first (at the
    open), then a dividend's ex-date (shares held at the previous close), then trades."""
    qmul = sp.ratio if rules.qmul is None else rules.qmul
    pdiv = sp.ratio if rules.pdiv is None else rules.pdiv
    split_lot = rules.split_lot or (lambda lot: True)
    lots: list[Lot] = []
    out = {"realized": {}, "change": None, "cil_cash": Fraction(0), "cil_pnl": Fraction(0),
           "divs": [], "snap": {}}
    events = [(sp.ex, 0, "split", None)]
    events += [(d.ex, 1, "div", d) for d in sp.divs if d.ex <= R]
    events += [(t.trade, 2, t.oid, t) for t in trades]
    for day, _, kind, obj in sorted(events, key=lambda e: e[:3]):
        if kind == "split":
            before = sum(lot.qty for lot in lots)
            for lot in lots:
                if split_lot(lot):
                    lot.qty, lot.price = lot.qty * qmul, lot.price / pdiv
            frac = sum(lot.qty for lot in lots) % 1
            if frac and rules.cil != "keep":
                last = max(lots, key=lambda lot: (lot.opened, lot.oid))
                last.qty -= frac
                prev = max(d for d in closes if d < sp.ex)
                px = (Fraction(closes[sp.ex].close) if rules.cil == "postclose"
                      else Fraction(closes[prev].close) / sp.ratio)
                cash = Fraction(0) if rules.cil == "ignore" else frac * px
                cost = Fraction(0) if rules.cil in ("ignore", "nocost") else frac * last.price
                out["cil_cash"], out["cil_pnl"] = cash, cash - cost
            out["change"] = sum(lot.qty for lot in lots) - before
            continue
        if kind == "div":
            held = sum(lot.qty for lot in lots)
            out["divs"].append((obj, held * obj.amount * (rules.div_mult_post if obj.ex >= sp.ex else 1)))
            continue
        t = obj
        px = Fraction(t.price)
        if t.side == "BUY":
            lots.append(Lot(t.oid, t.trade, Fraction(t.qty), px))
        else:
            left, pnl = Fraction(t.qty), Fraction(0)
            for lot in lots:
                take = min(left, lot.qty)
                pnl += take * (px - lot.price)
                lot.qty -= take
                left -= take
            out["realized"][t.oid] = pnl
            lots = [lot for lot in lots if lot.qty > 0]
        out["snap"][day] = (sum(lot.qty for lot in lots), sum(lot.qty * lot.price for lot in lots))
    out["lots"] = lots
    return out


def adjusted_close(sp: Split, b: Bar, factor: Fraction | None = None) -> Fraction:
    """The close on the post-split share basis (pre-ex closes divided by the ratio)."""
    f = sp.ratio if factor is None else factor
    return Fraction(b.close) / f if b.day < sp.ex else Fraction(b.close)


def returns_adjusted(sp: Split, closes, start: date, R: date, rules: Rules = Rules()) -> tuple:
    """Price and total return on split-adjusted closes; each dividend (per post-split share)
    reinvested at the pay-date (or ex-date) close."""
    f = sp.ratio if rules.ret_factor is None else rules.ret_factor
    a0, a1 = adjusted_close(sp, closes[start], f), adjusted_close(sp, closes[R], f)
    units = Fraction(1)
    if rules.reinvest != "none":
        for d in sp.divs:
            if start < d.ex <= R:
                per = d.amount / (f if d.ex < sp.ex else 1)
                if rules.div_unrestated:  # a pre-split amount not restated, a post-split one per old share
                    per *= sp.ratio if d.ex < sp.ex else 1 / sp.ratio
                when = d.pay if rules.reinvest == "pay" else d.ex
                units += units * per / adjusted_close(sp, closes[when], f)
    return a0, (a1 / a0 - 1) * 100, (units * a1 / a0 - 1) * 100


def own_report(sp: Split, trades, closes: dict[date, Bar], R: date, start: date, D: date, partial: str,
               last_sale: str, rules: Rules = Rules()) -> dict:
    bk = run_book(sp, trades, closes, R, rules)
    lots = bk["lots"]
    shares = sum(lot.qty for lot in lots)
    cost = sum(lot.qty * lot.price for lot in lots)
    close = Fraction(closes[R].close)
    qD, cD = bk["snap"][max(d for d in bk["snap"] if d <= D)]
    a0, pr, tr = returns_adjusted(sp, closes, start, R, rules)
    out = {"shares_held": shares, "share_change_corp_actions": bk["change"], "cost_basis_open": cost,
           "avg_cost_per_share": cost / shares if shares else Fraction(0),
           "avg_cost_restated": cD / qD / (sp.ratio if rules.pdiv is None else rules.pdiv),
           "market_value": shares * close, "unrealized_pnl": shares * close - cost,
           f"realized_pnl_{last_sale.lower()}": bk["realized"].get(last_sale, Fraction(0)),
           "realized_pnl_total": sum(bk["realized"].values()) + bk["cil_pnl"],
           "dividend_income": sum(a for d, a in bk["divs"] if d.pay <= R),
           "cash_in_lieu": bk["cil_cash"], "cash_in_lieu_pnl": bk["cil_pnl"],
           "adjusted_close_start": a0, "price_return_pct": pr, "total_return_pct": tr}
    for lot in lots:
        out[f"basis_per_share_{lot.oid.lower()}"] = lot.price
    out[f"shares_open_{partial.lower()}"] = next((lot.qty for lot in lots if lot.oid == partial), Fraction(0))
    return {k: float(v) for k, v in out.items()}


# ------------------------------------------------------------------ the check: as-booked units

def check_report(sp: Split, trades, closes: dict[date, Bar], R: date, start: date, D: date, partial: str,
                 last_sale: str) -> dict:
    """FIFO on the lots as booked (pre-split units); a post-split row of q shares at p is q/ratio
    original shares at p*ratio. The fractional share is priced in old shares at the old close.
    Dividend shares are counted from the trade rows. Returns: an actual as-traded holding of one
    share (split shares received, dividends bought back at the pay-date close), and for the price
    return a chain of daily close ratios."""
    r = sp.ratio
    lots = []  # [oid, opened, original shares open, original price]
    realized = {}
    cil_cash = cil_pnl = Fraction(0)
    split_done = False
    snap = {}
    for t in sorted(trades, key=lambda t: (t.trade, t.oid)):
        after = t.trade >= sp.ex
        if after and not split_done:
            split_done = True
            new = sum(lot[2] for lot in lots) * r
            frac_old = (new - math.floor(new)) / r
            if frac_old:
                last = max(lots, key=lambda lot: (lot[1], lot[0]))
                last[2] -= frac_old
                old_close = Fraction(closes[max(d for d in closes if d < sp.ex)].close)
                cil_cash, cil_pnl = frac_old * old_close, frac_old * (old_close - last[3])
        q = Fraction(t.qty) / r if after else Fraction(t.qty)
        unit_px = Fraction(t.price) * r if after else Fraction(t.price)
        if t.side == "BUY":
            lots.append([t.oid, t.trade, q, unit_px])
        else:
            pnl = Fraction(0)
            for lot in lots:
                take = min(q, lot[2])
                pnl += take * unit_px - take * lot[3]
                lot[2] -= take
                q -= take
            if q:
                raise Redraw("sale exceeds the open lots")
            realized[t.oid] = pnl
            lots = [lot for lot in lots if lot[2] > 0]
        if t.trade <= D:
            snap = {"q": sum(lot[2] for lot in lots), "c": sum(lot[2] * lot[3] for lot in lots)}
    shares = sum(lot[2] for lot in lots) * r
    cost = sum(lot[2] * lot[3] for lot in lots)
    close = Fraction(closes[R].close)

    def signed(t):
        return Fraction(t.qty) if t.side == "BUY" else -Fraction(t.qty)
    held_at_ex = sum(signed(t) for t in trades if t.trade < sp.ex)
    income = Fraction(0)
    for d in sp.divs:
        if d.pay > R:
            continue
        if d.ex < sp.ex:
            n = sum(signed(t) for t in trades if t.trade < d.ex)
        else:
            n = math.floor(held_at_ex * r) + sum(signed(t) for t in trades if sp.ex <= t.trade < d.ex)
        income += n * d.amount
    out = {"shares_held": shares, "share_change_corp_actions": math.floor(held_at_ex * r) - held_at_ex,
           "cost_basis_open": cost, "avg_cost_per_share": cost / shares, "market_value": close * shares,
           "unrealized_pnl": close * shares - cost,
           f"realized_pnl_{last_sale.lower()}": realized[last_sale],
           "realized_pnl_total": sum(realized.values()) + cil_pnl, "dividend_income": income,
           "cash_in_lieu": cil_cash, "cash_in_lieu_pnl": cil_pnl,
           "avg_cost_restated": snap["c"] / (snap["q"] * r)}
    for oid, _, q, p in lots:
        out[f"basis_per_share_{oid.lower()}"] = q * p / (q * r)
    out[f"shares_open_{partial.lower()}"] = next((lot[2] * r for lot in lots if lot[0] == partial), Fraction(0))
    # returns: chained daily ratios (price) and an as-traded holding of one share (total)
    days = sorted(d for d in closes if start <= d <= R)
    growth = Fraction(1)
    for d0, d1 in itertools.pairwise(days):
        g = Fraction(closes[d1].close) / Fraction(closes[d0].close)
        growth *= g * r if d0 < sp.ex <= d1 else g
    held, split_in = Fraction(1), start >= sp.ex
    for d in days[1:]:
        if not split_in and d >= sp.ex:
            held, split_in = held * r, True
        for dv in sp.divs:  # no split falls between a dividend's ex-date and pay date here
            if dv.pay == d and start < dv.ex <= R:
                held += held * dv.amount / Fraction(closes[d].close)
    out["price_return_pct"] = (growth - 1) * 100
    out["total_return_pct"] = (held * close / Fraction(closes[start].close) - 1) * 100
    out["adjusted_close_start"] = close / growth
    return {k: float(v) for k, v in out.items()}


# ------------------------------------------------------------------ valuation-service

MV, UCB = "MARKET_VALUE", "UNADJUSTED_COST_BASIS"


def vs_equity(req: dict) -> dict:
    """valuation-service measures for one COMMON_STOCK position. req: symbol, date (ISO), quantity,
    avg_cost (per share, sent as UNADJUSTED_COST_BASIS), price (per share), measures. Replies are
    recorded and replayed like ``fintekkers.value`` (same fixture file and modes)."""
    key = fk.request_key(req)
    m = fk.mode()
    if m == "replay":
        try:
            return fk._fixtures()[key]
        except KeyError:
            raise fk.NotRecorded(f"no recorded valuation-service reply for {key}: {req}") from None
    if m not in ("live", "record"):
        raise ValueError(f"VB_FINTEKKERS must be live, record or replay, not {m!r}")
    import pytz
    from fintekkers.models.position.measure_pb2 import MeasureProto as M
    from fintekkers.models.position.position_pb2 import PositionProto
    from fintekkers.models.position.position_util_pb2 import MeasureMapEntry
    from fintekkers.models.price.price_pb2 import PriceProto
    from fintekkers.models.security.product_type_pb2 import ProductTypeProto
    from fintekkers.models.security.security_pb2 import SecurityProto
    from fintekkers.models.util.uuid_pb2 import UUIDProto
    from fintekkers.wrappers.models.security.product_inputs import for_security
    from fintekkers.wrappers.models.util.serialization import ProtoSerializationUtil as S
    from fintekkers.wrappers.requests.valuation import ValuationRequests

    sec = SecurityProto(uuid=UUIDProto(raw_uuid=uuid.UUID(key + "0" * 8).bytes),
                        product_type=ProductTypeProto.Value("COMMON_STOCK"), issuer_name=req["symbol"])
    price = PriceProto(price=S.serialize(Decimal(req["price"])), security=sec)
    position = PositionProto(measures=[
        MeasureMapEntry(measure=M.DIRECTED_QUANTITY, measure_decimal_value=S.serialize(Decimal(req["quantity"]))),
        MeasureMapEntry(measure=M.UNADJUSTED_COST_BASIS, measure_decimal_value=S.serialize(Decimal(req["avg_cost"])))])
    d = date.fromisoformat(req["date"])
    as_of = pytz.utc.localize(datetime(d.year, d.month, d.day, 21))
    request = ValuationRequests.typed(S.serialize(as_of), for_security(sec, price), position,
                                      [M.Value(n) for n in req["measures"]])
    resp = fk._get_stub().RunValuation(request, timeout=30)
    reply = {"measures": {M.Name(e.measure): float(S.deserialize(e.measure_decimal_value))
                          for e in resp.measure_results},
             "warnings": [w.detail.message_for_user for w in resp.summary.warnings]}
    if m == "record":
        fk._save(key, reply)
    return reply


def unrealized_pnl(req: dict, reply: dict) -> float:
    """The service's MARKET_VALUE less the cost sent to it. valuation-service returns no P&L since
    VS-241 (it comes from ledger-service positions)."""
    cost = Decimal(req["quantity"]) * Decimal(req["avg_cost"])
    return float(Decimal(str(fk.measure(reply, MV))) - cost)


def dec(x: Fraction, places: int = 12) -> str:
    q = Decimal(x.numerator) / Decimal(x.denominator)
    return str(q.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP))


# ------------------------------------------------------------------ build

def settle_day(sp: Split, days: list[date], d: date) -> date:
    open_days = [x for x in days if x > d and x not in sp.bank_holidays]
    if len(open_days) < sp.settle_lag:
        raise Redraw("settlement beyond the price window")
    return open_days[sp.settle_lag - 1]


def build(rng: random.Random, iid: str) -> Instance:
    symbols = sorted(SPLITS)
    try:  # rotate through the splits by instance index so every set covers all three
        sp = SPLITS[symbols[int(iid.rsplit("-", 1)[-1]) % len(symbols)]]
    except ValueError:
        sp = SPLITS[rng.choice(symbols)]
    bs = bars(sp.symbol)
    days = [b.day for b in bs]
    by_day = {b.day: b for b in bs}
    ie = days.index(sp.ex)
    r = sp.ratio

    def lot_qty():
        return rng.randint(*sp.lot_range) * sp.lot_unit

    def exec_px(d):
        b = by_day[d]
        lo, hi = int(b.low * 100), int(b.high * 100)
        return Decimal(rng.randint(lo, hi)) / 100

    d1 = days[ie - rng.randint(*sp.first_lot)]
    d2 = days[ie - rng.randint(9, 18)]
    due_bill = [d for d in days[:ie] if sp.record and d > sp.record]
    d3 = rng.choice(due_bill) if due_bill and rng.random() < 0.75 else days[ie - rng.randint(1, 6)]
    if not d1 < d2 < d3:
        raise Redraw("lot order")
    q1, q2, q3 = lot_qty(), lot_qty(), lot_qty()
    if r.denominator > 1 and (q1 + q2 + q3) % r.denominator == 0:
        raise Redraw("no fractional share")
    oid = [f"E{o}" for o in rng.sample(range(1_000_000, 9_999_999), 6)]
    trades = []

    def add(n, d, side, q):
        trades.append(Trade(oid[n], d, settle_day(sp, days, d), side, q, exec_px(d)))
    add(0, d1, "BUY", q1)
    add(1, d2, "BUY", q2)
    add(2, d3, "BUY", q3)
    rem1 = q1
    if rng.random() < 0.5:  # a sale before the split: part of the first lot
        sold = rng.randint(max(1, q1 // 5), max(1, 4 * q1 // 5))
        if sold >= q1:
            raise Redraw("pre-split sale")
        add(3, days[rng.randint(days.index(d2) + 1, ie - 1)], "SELL", sold)
        rem1 -= sold
    # post-split sales: the rest of lot 1 and part of lot 2 (post-split shares)
    a, b = rem1 * r, q2 * r
    lo, hi = math.floor(a) + 1, math.ceil(a + b) - 1
    if hi - lo < 4:
        raise Redraw("post-split sale range")
    post_total = rng.randint(lo, hi)
    if rng.random() < 0.5:
        first = rng.randint(post_total // 4, 3 * post_total // 4)
        add(4, days[ie + rng.randint(2, 12)], "SELL", first)
        last_sale = oid[5]
        add(5, days[ie + rng.randint(13, 26)], "SELL", post_total - first)
    else:
        last_sale = oid[4]
        add(4, days[ie + rng.randint(2, 20)], "SELL", post_total)
    R = days[ie + rng.randint(30, min(48, len(days) - ie - 3))]
    if any(d.ex <= R < d.pay for d in sp.divs):
        raise Redraw("a dividend receivable on the report date")
    start = days[ie - rng.randint(*sp.start_back)]
    if not any(start < d.ex <= R for d in sp.divs):
        raise Redraw("no dividend in the return window")
    D = days[rng.randint(days.index(d2), ie - 1)]  # a date before the split, both first lots held
    partial = oid[1]
    first_file_day = min(start, d1) - timedelta(days=7)
    window = [b for b in bs if first_file_day <= b.day <= R]

    answers = own_report(sp, trades, by_day, R, start, D, partial, last_sale)
    check = check_report(sp, trades, by_day, R, start, D, partial, last_sale)

    # FinTekkers: market value and unrealized P&L of the split-adjusted position
    bk = run_book(sp, trades, by_day, R)
    shares = sum(lot.qty for lot in bk["lots"])
    avg = sum(lot.qty * lot.price for lot in bk["lots"]) / shares
    req = {"symbol": sp.symbol, "date": R.isoformat(), "quantity": dec(shares, 0), "avg_cost": dec(avg),
           "price": str(by_day[R].close), "measures": [MV, UCB]}
    reply = vs_equity(req)
    answers["market_value"] = fk.measure(reply, MV)
    answers["unrealized_pnl"] = unrealized_pnl(req, reply)

    open_oids = [lot.oid for lot in bk["lots"]]
    money_tol, px_tol = ab(0.01), ab(0.0001)
    basis = f"on the share basis in force on {R}"
    outputs = [
        Output("shares_held", "shares", ab(0.001), f"{sp.symbol} shares held at the close on {R}"),
        Output("share_change_corp_actions", "shares", ab(0.001),
               "net change in the account's share count from corporate actions (negative if reduced)"),
        Output(f"shares_open_{partial.lower()}", "shares", ab(0.001),
               f"shares of order {partial} still open on {R}"),
        *[Output(f"basis_per_share_{o.lower()}", "USD per share", px_tol,
                 f"cost per share of the open lot from order {o}, {basis}") for o in open_oids],
        Output("avg_cost_per_share", "USD per share", px_tol, "average cost per share of the shares held"),
        Output("avg_cost_restated", "USD per share", px_tol,
               f"average cost per share of the shares held at the close on {D}, {basis}"),
        Output("cost_basis_open", "USD", money_tol, "total cost of the shares held"),
        Output("market_value", "USD", money_tol, f"market value of the shares held at the {R} close"),
        Output("unrealized_pnl", "USD", money_tol, f"unrealized P&L of the shares held at the {R} close"),
        Output(f"realized_pnl_{last_sale.lower()}", "USD", money_tol, f"realized P&L of order {last_sale}"),
        Output("realized_pnl_total", "USD", money_tol,
               "realized P&L of all disposals (sales and any cash in lieu of fractional shares)"),
        Output("dividend_income", "USD", money_tol, f"cash dividends received up to {R}"),
        *([Output("cash_in_lieu", "USD", money_tol, "cash received in lieu of a fractional share"),
           Output("cash_in_lieu_pnl", "USD", money_tol, "realized P&L of the fractional share paid in cash")]
          if r.denominator > 1 else []),
        Output("adjusted_close_start", "USD per share", px_tol, f"the {start} close, {basis}"),
        Output("price_return_pct", "%", bp(0.1), f"price return from the {start} close to the {R} close"),
        Output("total_return_pct", "%", bp(0.1),
               f"total return from the {start} close to the {R} close, each dividend reinvested at the "
               "close on its pay date"),
    ]
    names = {o.name for o in outputs}
    answers = {k: v for k, v in answers.items() if k in names}
    check = {k: v for k, v in check.items() if k in names}

    def var(**kw):
        return {k: v for k, v in own_report(sp, trades, by_day, R, start, D, partial, last_sale,
                                            Rules(**kw)).items() if k in names}
    rets = ("price_return_pct", "adjusted_close_start", "total_return_pct")
    variants = {
        "split-not-applied-to-shares": var(qmul=Fraction(1), pdiv=Fraction(1), cil="keep"),
        "cost-basis-not-divided": var(pdiv=Fraction(1)),
        "split-applied-twice": var(qmul=r * r, pdiv=r * r, ret_factor=r * r),
        "ratio-inverted": var(qmul=1 / r, pdiv=1 / r, ret_factor=1 / r, cil="keep"),
        "price-return-from-raw-closes": {k: v for k, v in var(ret_factor=Fraction(1)).items() if k in rets},
        "total-return-without-dividends": {"total_return_pct": var(reinvest="none")["total_return_pct"]},
        "dividend-reinvested-at-ex-date": {"total_return_pct": var(reinvest="ex")["total_return_pct"]},
        "dividend-per-pre-split-share": {k: v for k, v in var(
            div_mult_post=1 / r, div_unrestated=True).items() if k in ("dividend_income", "total_return_pct")},
    }
    if r.denominator > 1:
        variants["fractional-shares-kept"] = var(cil="keep")
        variants["cash-in-lieu-ignored"] = var(cil="ignore")
        variants["fraction-cost-not-allocated"] = var(cil="nocost")
        variants["cash-in-lieu-at-first-new-close"] = var(cil="postclose")
    if sp.record and d3 > sp.record:
        variants["split-by-record-date"] = var(split_lot=lambda lot: lot.opened <= sp.record)

    divs_paid = [(d, Fraction(a)) for d, a in bk["divs"] if d.pay <= R]
    account = f"XXXX-{rng.randint(1000, 9999)}"
    files = [
        DataFile("statement.csv", trades_csv(sp, trades, divs_paid, account, R),
                 "the account's activity export from its broker (newest first)"),
        DataFile(f"{sp.symbol}_prices.csv", prices_csv(window),
                 "daily as-traded (unadjusted) open, high, low and close per share in USD, "
                 "from Yahoo Finance's chart data, restated to the prices as traded"),
        DataFile(f"{sp.symbol}_issuer_notices.txt", notice_text(sp.symbol),
                 "the issuer's published notices for the period (SEC filing and press-release text)"),
    ]
    question = (
        f"You are the operations analyst for account {account}, which holds {sp.symbol} only. The files are "
        f"the account's broker activity export, {sp.symbol}'s daily as-traded prices and the issuer's "
        f"published notices. Prepare the position, P&L and return report as of the close on {R}. "
        "Definitions: lots are relieved first-in first-out; a lot's cost is its trade price times its shares "
        "(no fees); realized P&L covers every disposal; P&L excludes dividends; market value uses the report "
        f"date's close; every share count and per-share figure is on the share basis in force on {R}; the "
        "total return reinvests each cash dividend at the close on its pay date. Report: "
        + ", ".join(o.name for o in outputs) + " (see the output list)."
    )
    sources = [
        (f"answers: own event engine (exact fractions, FIFO, split applied to every lot open at the ex-date "
        f"{sp.ex}: shares x {r}, cost per share / {r}; GE fractional share removed from the latest lot and "
        "paid at the prior close x 8; dividends on the shares held at the previous close; returns on "
        f"split-adjusted closes); market_value and unrealized_pnl: {VS} COMMON_STOCK {MV}, less cost, for "
        f"the split-adjusted position (DIRECTED_QUANTITY and {UCB}; FinTekkers has no split model, so the "
        "split is applied before the call); split and dividend terms from the issuer's filings; "
        "as-traded prices from Yahoo chart data with later splits reversed"),
        ("check: FIFO in as-booked units (post-split rows converted back by the ratio, fractional share in "
        "old shares at the old close), dividend shares counted from the trade rows, total return by "
        "holding one as-traded share through the split and reinvesting dividends, price return by "
        "chaining daily close ratios"),
    ]
    return Instance(
        id=iid, area=AREA, level=4, template=NAME,
        instrument={"type": "equity account position, P&L and return report", "symbol": sp.symbol,
                    "account": account, "currency": "USD"},
        market={"report_date": R.isoformat(), "return_window": [start.isoformat(), R.isoformat()],
                "files": [f.name for f in files]},
        question=question, outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants), sources=sources,
        tracks=["analyst"], files=files,
    )


register(Template(NAME, AREA, 4, retrying(build),
                  "stock split (NVDA 10:1, AAPL 4:1, GE 1:8 with cash in lieu) and dividends: post-split "
                  "shares, lot basis, MV, FIFO P&L, dividend income, price and total return from raw files"))
