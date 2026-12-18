"""Desk analyst templates (analyst track only, level 4): raw files in, a desk report out.

- ``bonds.blotter-pnl-analyst``: an OMS trade-blotter export (synthetic trades, labelled so in
  the file) for a small Treasury book over about seven weeks, and the real FedInvest price file
  for the report date. Report: trade-date and settlement-date positions, market value with
  accrued interest, accrued interest bought and sold, coupons received, realized and unrealized
  P&L, realized tax P&L (FIFO lots, adjusted basis at constant yield, ratable by day within an
  accrual period), the adjusted basis of an open lot and a few per-CUSIP lines.
- ``bonds.fedinvest-bad-day-analyst``: FedInvest's 4 Dec 2026 file as FinTekkers' loader saw it
  (END OF DAY 0 on every row) and the previous day's normal file. Build a clean price set for a
  desk list of 15 Treasuries under the desk's stated price policy (end of day, else the buy/sell
  midpoint, else the one side quoted, else flag), then yields, simple interpolated par yields at
  2/5/10 years and their change from the previous day.

Raw sources (frozen gzipped in ``valuation_bench/data/desk``):

- TreasuryDirect FedInvest ``securityprice.csv`` (the page's CSV FORMAT download: no header;
  CUSIP, security type, rate as a decimal, maturity, call date, BUY, SELL, END OF DAY), fetched
  once on 18 Dec 2026 for 25 Nov, 1 Dec and 3 Dec 2026 (shipped whole), and for every business
  day from 13 Oct to 3 Dec 2026 (only the END OF DAY of 36 candidate CUSIPs kept, in
  ``trade_eod.json.gz``, to price the synthetic trades near the market).
- 4 Dec 2026: FedInvest has since back-filled END OF DAY, but FinTekkers' price DB (read-only,
  18 Dec) holds no mid for any 4 Dec row and its bid/ask equal the file's SELL/BUY on all 464
  stored rows (MDI-183: since 27 Nov FedInvest published END OF DAY 0). The shipped file is the
  18 Dec download with END OF DAY set to 0.000000, i.e. the file as the loader saw it.
- ``treasury_ref.json.gz``: product type and dated date per note/bond CUSIP, from FinTekkers'
  ledger (SecurityService, read-only), for the valuation-service requests.

Ground truth (``answers``): FinTekkers. Blotter: valuation-service MARKET_VALUE,
ACCRUED_INTEREST, PROFIT_LOSS, ADJUSTED_COST_BASIS and TAX_PROFIT_LOSS chained per position, lots
passed as in ``chained.vs_lots`` (open date = the lot's trade date; the service settles a lot on
the product's own convention, T+1 SIFMA, whatever the request's lag, so accrual and amortisation
start at settlement); trade- vs settlement-date positions as the ledger's two
position views. Bad day: the MDI-183 store rule (SELL as bid, BUY as ask, END OF DAY as mid, a
zero side unset) resolved by ledger-models ``Price.get_price_quote`` (LM-508: price, else the
bid/ask midpoint, else the one side), then valuation-service YIELD_TO_MATURITY. ``check``: our
own code from the raw files (exact-fraction FIFO, QuantLib accrued and coupons, the closed-form
constant-yield basis of ``chained``; a plain-Python price policy and QuantLib yields).

Stated: the report definitions (what market value and each P&L include, FIFO, the price
column/policy, the par-yield interpolation). Unstated: reading the formats (32nds, decimal
rates, MM/DD/YYYY, blank = 0 in FedInvest), act/act ICMA accrual, T+1 regular settlement on the
SIFMA calendar for the yields, constant-yield premium amortisation.
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import random
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from functools import cache
from pathlib import Path

from .. import fintekkers as fk
from ..core import DataFile, Instance, Output, Template, register
from .bonds import (
    Redraw,
    ab,
    add_business_days,
    bp,
    coupon_dates,
    iso,
    keep_distinct,
    qd,
    ql_bond,
    ql_yield,
    retrying,
)
from .bonds_hard import bond_holidays, vs_value
from .chained import basis_closed_form, basis_variant, vs_lots

AREA = "bonds"
VS = fk.SERVICE
DATA = Path(__file__).resolve().parents[1] / "data" / "desk"
HOL = frozenset(bond_holidays(date(2026, 9, 1), date(2027, 1, 31)))
REPORT_DATES = (date(2026, 11, 25), date(2026, 12, 1), date(2026, 12, 3))
MV, AI, PL, ACB, TPL, YTM = ("MARKET_VALUE", "ACCRUED_INTEREST", "PROFIT_LOSS", "ADJUSTED_COST_BASIS",
                             "TAX_PROFIT_LOSS", "YIELD_TO_MATURITY")


# ------------------------------------------------------------------ raw data

def raw(name: str) -> bytes:
    return gzip.decompress((DATA / name).read_bytes())


@dataclass(frozen=True)
class Row:
    """One FedInvest CSV row, as published (blank prices are 0)."""

    cusip: str
    kind: str
    rate: str  # decimal, e.g. "0.04375"
    maturity: date
    buy: str
    sell: str
    eod: str

    @property
    def coupon(self) -> float:  # percent
        return float(Decimal(self.rate) * 100)


def parse_fedinvest(data: bytes) -> dict[str, Row]:
    out = {}
    for r in csv.reader(io.StringIO(data.decode("latin-1"))):
        if not r:
            continue
        out[r[0]] = Row(r[0], r[1], r[2], datetime.strptime(r[3], "%m/%d/%Y").date(), r[5], r[6], r[7])
    return out


@cache
def fedinvest(name: str) -> dict[str, Row]:
    return parse_fedinvest(raw(name))


@cache
def ref() -> dict[str, tuple[str, str]]:
    """CUSIP -> (product type, dated date) from FinTekkers' ledger."""
    return {c: tuple(v) for c, v in json.loads(raw("treasury_ref.json.gz")).items()}


@cache
def trade_eod() -> dict:
    return json.loads(raw("trade_eod.json.gz"))


def bday(d: date, n: int = 1) -> date:
    return add_business_days(d, n, HOL)


def frac_text(c: float) -> str:
    whole, part = int(c), round((c - int(c)) * 8)
    tail = {0: "", 1: " 1/8", 2: " 1/4", 3: " 3/8", 4: " 1/2", 5: " 5/8", 6: " 3/4", 7: " 7/8"}[part]
    return f"{whole}{tail}" if whole or not tail else tail.strip()


def ticker(row: Row) -> str:
    return f"T {frac_text(row.coupon)} {row.maturity.strftime('%m/%d/%y')}"


def vreq(row: Row, settle: date, clean, face, measures, lots=None) -> dict:
    kind, dated = ref()[row.cusip]
    req = {"product_type": kind, "coupon": row.coupon, "frequency": 2, "day_count": "ACT_ACT_ICMA",
           "issue_date": dated, "maturity_date": iso(row.maturity), "settlement": iso(settle),
           "clean_price": float(clean), "face": float(face), "measures": list(measures)}
    if lots is not None:
        req["lots"] = [[iso(s), float(q), float(p)] for s, q, p in lots]
    return req


def ql_accrued(row: Row, d: date) -> Fraction:
    """QuantLib accrued interest per 100 at settlement date d."""
    return Fraction(ql_bond(row.coupon, row.maturity, d, "act/act-icma").accruedAmount(qd(d)))


# ================================================================== A. blotter -> positions and P&L

@dataclass(frozen=True)
class Trade:
    tid: str
    trade: date
    settle: date
    side: str  # BUY | SELL
    cusip: str
    face: int
    price: Fraction  # clean, per 100
    status: str = "NEW"  # NEW | CANCELLED


def price_text(p: Fraction, rng: random.Random) -> str:
    """A clean price on the 1/256 grid as an OMS shows it: decimal, or 32nds with '+' or an 8ths digit."""
    if rng.random() < 0.4:
        return f"{float(p):.8f}".rstrip("0").rstrip(".")
    handle = int(p)
    t256 = int((p - handle) * 256)
    ticks, e = divmod(t256, 8)
    if e == 0:
        return f"{handle}-{ticks:02d}"
    if e == 4 and rng.random() < 0.7:
        return f"{handle}-{ticks:02d}+"
    return f"{handle}-{ticks:02d}{e}"


def coupon_events(row: Row, start: date, end: date) -> list[tuple[date, date]]:
    """(coupon date, payment date) for coupons dated in (start, end]."""
    out = []
    for d in coupon_dates(row.maturity, 2, start)[1:]:
        if d > end + timedelta(10):
            break
        if start < d:
            pay = d if d.weekday() < 5 and d not in HOL else bday(d, 1)
            out.append((d, pay))
    return out


def lots_after(trades: list[Trade], asof_field: str, R: date, lifo=False):
    """Per CUSIP: open lots [(settle, face, price)] and relieved pieces from sales, over the trades
    whose trade (or settle) date is on or before R; sales relieve first-in (or last-in) lots."""
    open_lots: dict[str, list[list]] = {}
    relieved = []  # (sale trade, lot settle, face, lot price)
    for t in sorted(trades, key=lambda t: (t.trade, t.tid)):
        if getattr(t, asof_field) > R:
            continue
        q = open_lots.setdefault(t.cusip, [])
        if t.side == "BUY":
            q.append([t.settle, Fraction(t.face), t.price])
            continue
        left = Fraction(t.face)
        while left:
            lot = q[-1] if lifo else q[0]
            take = min(left, lot[1])
            relieved.append((t, lot[0], take, lot[2]))
            lot[1] -= take
            left -= take
            if not lot[1]:
                q.remove(lot)
    return {c: [tuple(x) for x in v] for c, v in open_lots.items() if v}, relieved


@dataclass
class Book:
    R: date
    rows: dict[str, Row]  # the report date's FedInvest rows
    trades: list[Trade]  # including the cancelled one
    A: str  # the premium bond partly sold
    sample_mv: list[str]
    sample_upl: list[str]
    unsettled: str  # a CUSIP whose trade- and settlement-date positions differ


def own_report(b: Book, *, lifo=False, clean_pnl=False, clean_mv=False, td_as_sd=False, sd_as_td=False,
               accrued_shift=0, trade_date_accrued=False, with_cancelled=False, amort="constant-yield") -> dict:
    """The report from the raw files by our own code (exact fractions; QuantLib accrued)."""
    trades = [t for t in b.trades if with_cancelled or t.status != "CANCELLED"]
    R = b.R
    mark_date = bday(R, accrued_shift) if accrued_shift else R

    def ai(c, d):
        return ql_accrued(b.rows[c], d)

    def eod(c):
        return Fraction(b.rows[c].eod)
    td_lots, relieved = lots_after(trades, "trade", R, lifo)
    sd_lots, _ = lots_after(trades, "settle", R, lifo)
    face_td = {c: sum(x[1] for x in v) for c, v in td_lots.items()}
    face_sd = {c: sum(x[1] for x in v) for c, v in sd_lots.items()}
    if td_as_sd:
        face_td = face_sd
    if sd_as_td:
        face_sd = face_td

    def mv(c, face):
        return face * (eod(c) + (0 if clean_mv else ai(c, mark_date))) / 100
    out = {"market_value_td": sum(mv(c, f) for c, f in face_td.items()),
           "market_value_sd": sum(mv(c, f) for c, f in face_sd.items()),
           "accrued_in_market_value": sum(f * ai(c, mark_date) / 100 for c, f in face_td.items())}
    for c in b.sample_mv:
        out[f"mv_{c}"] = mv(c, face_td.get(c, 0))
    out[f"face_td_{b.unsettled}"] = face_td.get(b.unsettled, 0)
    out[f"face_sd_{b.unsettled}"] = face_sd.get(b.unsettled, 0)
    bought = sold = Fraction(0)
    for t in trades:
        a = t.face * ai(t.cusip, t.trade if trade_date_accrued else t.settle) / 100
        if t.side == "BUY":
            bought += a
        else:
            sold += a
    out["accrued_bought"], out["accrued_sold"] = bought, sold

    realized = tax = Fraction(0)
    for t, lot_settle, q, lot_px in relieved:
        row = b.rows[t.cusip]
        carry = 0 if clean_pnl else ai(t.cusip, t.settle) - ai(t.cusip, lot_settle)
        realized += q * (t.price - lot_px + carry) / 100
        basis = amortised(row, lot_settle, lot_px, t.settle, amort)
        tax += q * (t.price - basis) / 100
    out["realized_pnl"], out["realized_tax_pnl"] = realized, tax
    upl = {}
    for c, lots in td_lots.items():
        upl[c] = sum(q * (eod(c) - px + (0 if clean_pnl else ai(c, R) - ai(c, s))) / 100 for s, q, px in lots)
    out["unrealized_pnl"] = sum(upl.values())
    for c in b.sample_upl:
        out[f"unrealized_{c}"] = upl.get(c, 0)
    a_lots = td_lots[b.A]
    out[f"adjusted_basis_{b.A}"] = (sum(q * amortised(b.rows[b.A], s, px, R, amort) for s, q, px in a_lots)
                                    / sum(q for _, q, _ in a_lots))
    out["coupons_received"] = coupons_ql(b, trades)
    return {k: float(v) for k, v in out.items()}


def amortised(row: Row, settle: date, px: Fraction, asof: date, how: str) -> Fraction:
    if how == "none":
        return Fraction(px)
    if how == "constant-yield":
        return Fraction(basis_closed_form(row.coupon, row.maturity, settle, float(px), asof))
    return Fraction(basis_variant(row.coupon, row.maturity, settle, float(px), asof, how))


def coupons_ql(b: Book, trades: list[Trade]) -> Fraction:
    """QuantLib's cash flows: each coupon dated after the first settlement and paid by the report
    date, times the face settled before the coupon date."""
    total = Fraction(0)
    first = min(t.settle for t in trades)
    for c in {t.cusip for t in trades}:
        row = b.rows[c]
        bond = ql_bond(row.coupon, row.maturity, first, "act/act-icma")
        for cf in bond.cashflows():
            d = cf.date()
            cd = date(d.year(), d.month(), d.dayOfMonth())
            if not first < cd <= b.R or cd == row.maturity:
                continue
            held = sum((t.face if t.side == "BUY" else -t.face) for t in trades if t.cusip == c and t.settle < cd)
            total += Fraction(cf.amount()) * held / 100
    return total


def coupons_own(b: Book, trades: list[Trade]) -> float:
    total = Fraction(0)
    first = min(t.settle for t in trades)
    for c in {t.cusip for t in trades}:
        row = b.rows[c]
        for cd, pay in coupon_events(row, first, b.R):
            if cd > b.R:
                continue
            held = sum((t.face if t.side == "BUY" else -t.face) for t in trades if t.cusip == c and t.settle < cd)
            total += Fraction(row.rate) * 100 / 2 * held / 100
    return float(total)


def service_report(b: Book) -> tuple[dict, list[str]]:
    """The report from valuation-service measures, chained per position."""
    trades = [t for t in b.trades if t.status != "CANCELLED"]
    R = b.R
    td_lots, relieved = lots_after(trades, "trade", R)
    sd_lots, _ = lots_after(trades, "settle", R)
    # the service opens a lot on its trade date and settles it on the product's convention (T+1 SIFMA)
    opened = {(t.cusip, t.settle): t.trade for t in trades if t.side == "BUY"}

    def svc_lots(c, lots):
        for s, _, _ in lots:
            if bday(opened[(c, s)]) != s:
                raise Redraw("a lot sent to the service must settle regular T+1")
        return [(opened[(c, s)], q, px) for s, q, px in lots]
    out, mv_td, upl = {}, {}, {}
    acc_total = Fraction(0)
    for c, lots in td_lots.items():
        row = b.rows[c]
        face = sum(q for _, q, _ in lots)
        if all(s <= R for s, _, _ in lots):
            meas = [MV, AI, PL] + ([ACB] if c == b.A else [])
            m = vs_lots(vreq(row, R, row.eod, face, meas, svc_lots(c, lots)))["measures"]
            mv_td[c], upl[c] = fk.measure({"measures": m}, MV), fk.measure({"measures": m}, PL)
            if c == b.A:
                out[f"adjusted_basis_{c}"] = fk.measure({"measures": m}, ACB)
        else:  # an unsettled purchase: cost includes the accrued interest payable at its settlement
            if len(lots) != 1:
                raise Redraw("unsettled lot mixed with settled lots")
            (s, q, px), = lots
            m = vs_value(vreq(row, R, row.eod, face, [MV, AI]))["measures"]
            paid = fk.measure(vs_value(vreq(row, s, px, q, [AI])), AI)
            mv_td[c] = m[MV]
            upl[c] = m[MV] - float(px * q / 100) - paid
        acc_total += Fraction(fk.measure({"measures": m}, AI))
    mv_sd = {}
    for c, lots in sd_lots.items():
        face = sum(q for _, q, _ in lots)
        if c in td_lots and face == sum(q for _, q, _ in td_lots[c]):
            mv_sd[c] = mv_td[c]
        else:
            mv_sd[c] = fk.measure(vs_value(vreq(b.rows[c], R, b.rows[c].eod, face, [MV])), MV)
    out["market_value_td"] = sum(mv_td.values())
    out["market_value_sd"] = sum(mv_sd.values())
    out["accrued_in_market_value"] = float(acc_total)
    for c in b.sample_mv:
        out[f"mv_{c}"] = mv_td.get(c, 0.0)
    out[f"face_td_{b.unsettled}"] = float(sum(q for _, q, _ in td_lots.get(b.unsettled, [])))
    out[f"face_sd_{b.unsettled}"] = float(sum(q for _, q, _ in sd_lots.get(b.unsettled, [])))
    bought = sold = 0.0
    for t in trades:
        a = fk.measure(vs_value(vreq(b.rows[t.cusip], t.settle, t.price, t.face, [AI])), AI)
        if t.side == "BUY":
            bought += a
        else:
            sold += a
    out["accrued_bought"], out["accrued_sold"] = bought, sold
    realized = tax = 0.0
    by_sale: dict[str, list] = {}
    for t, s, q, px in relieved:
        by_sale.setdefault(t.tid, [t, []])[1].append((s, q, px))
    for t, lots in by_sale.values():
        m = vs_lots(vreq(b.rows[t.cusip], t.settle, t.price, t.face, [PL, TPL, ACB], svc_lots(t.cusip, lots)))
        realized += fk.measure(m, PL)
        tax += fk.measure(m, TPL)
    out["realized_pnl"], out["realized_tax_pnl"] = realized, tax
    out["unrealized_pnl"] = sum(upl.values())
    for c in b.sample_upl:
        out[f"unrealized_{c}"] = upl.get(c, 0.0)
    out["coupons_received"] = coupons_own(b, trades)
    return out, [f"{c}: {VS} {f'{MV}, {AI}, {PL}'}" for c in td_lots]


def blotter_csv(b: Book, rng: random.Random) -> str:
    acct = f"TSY-{rng.randint(10, 99)}"
    lines = ["# SYNTHETIC TRADES generated for Valuation Bench: not real executions. Trade prices are set near",
             "# the FedInvest END OF DAY price of each trade date; quantities and counterparties are invented.",
             f"# OMS blotter export, account {acct}, run {b.R.strftime('%m/%d/%Y')} 18:05 ET"]
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["Trade ID", "Trade Date", "Settle Date", "Side", "CUSIP", "Security", "Quantity", "Price",
                "Accrued", "Status", "Counterparty"])
    dealers = ["DLR-BARC", "DLR-JPM", "DLR-CITI", "DLR-GS", "DLR-MS", "DLR-BNP", "DLR-TD", "DLR-RBC"]
    for t in sorted(b.trades, key=lambda t: (t.trade, t.tid)):
        row = b.rows[t.cusip]
        acc = ""
        if rng.random() < 0.5:
            acc = f"{float(t.face * ql_accrued(row, t.settle) / 100):,.2f}"
        w.writerow([t.tid, t.trade.strftime("%m/%d/%Y"), t.settle.strftime("%m/%d/%Y"), t.side, t.cusip,
                    ticker(row), f"{t.face:,}", price_text(t.price, rng), acc, t.status, rng.choice(dealers)])
    return "\n".join(lines) + "\n" + buf.getvalue()


def build_blotter(rng: random.Random, iid: str) -> Instance:
    R = rng.choice(REPORT_DATES)
    rows = fedinvest(f"fedinvest_{R}.csv.gz")
    hist = trade_eod()
    days = [date.fromisoformat(d) for d in hist["days"] if date.fromisoformat(d) < R]
    days = [d for d in days if (R - d).days <= 52]
    n = len(days)
    A = rng.choice(hist["premium"])
    B, C, D = rng.sample(hist["others"], 3)

    def px_on(c, d):
        e = Fraction(hist["eod"][c][iso(d)]) if d < R else Fraction(rows[c].eod)
        return e + Fraction(rng.randint(-3, 3), 256)

    def pick(lo, hi):
        return days[rng.randrange(int(lo * n), max(int(lo * n) + 1, int(hi * n)))]
    t1, t2 = pick(0, 0.3), pick(0.35, 0.65)
    t3 = R if rng.random() < 0.5 else pick(0.75, 1.0)
    f1, f2 = rng.randint(2, 8) * 500_000, rng.randint(2, 8) * 500_000
    sold = f1 + rng.randint(1, f2 // 250_000 - 1) * 250_000
    tid = iter(range(10 ** 6, 10 ** 7))

    def mk(t, side, c, face, settle=None, status="NEW"):
        return Trade(f"T{next(tid)}", t, settle or bday(t), side, c, face, px_on(c, t) if t <= R else None, status)
    trades = [mk(t1, "BUY", A, f1), mk(t2, "BUY", A, f2), mk(t3, "SELL", A, sold)]
    tb = pick(0, 0.6)
    bad = mk(tb, "BUY", B, rng.randint(2, 12) * 500_000, status="CANCELLED")
    good = replace(bad, tid=f"T{next(tid)}", face=bad.face + rng.choice([-1, 1]) * rng.randint(1, 3) * 250_000,
                   status="NEW")
    trades += [bad, good, mk(pick(0.2, 0.9), "BUY", C, rng.randint(2, 12) * 500_000)]
    if rng.random() < 0.5:
        trades.append(mk(R, "BUY", D, rng.randint(2, 10) * 500_000))
    else:  # negotiated T+2 from the day before
        trades.append(mk(days[-1], "BUY", D, rng.randint(2, 10) * 500_000, settle=bday(days[-1], 2)))
    trades.sort(key=lambda t: (t.trade, t.tid))
    n0 = rng.randint(410000, 480000)  # OMS ids in booking order
    trades = [replace(t, tid=f"T{n0 + 7 * k + rng.randint(0, 6)}") for k, t in enumerate(trades)]
    live = [t for t in trades if t.status != "CANCELLED"]
    # no trade settles near a coupon date of its security (who gets the coupon would be ambiguous)
    for t in trades:
        for cd, pay in coupon_events(rows[t.cusip], t.settle - timedelta(10), t.settle + timedelta(10)):
            if cd - timedelta(3) <= t.settle <= pay + timedelta(1):
                raise Redraw("settles next to a coupon date")
    first = min(t.settle for t in live)
    events = [(c, cd, pay) for c in {t.cusip for t in live} for cd, pay in coupon_events(rows[c], first, R)]
    if any(cd <= R < pay for _, cd, pay in events):
        raise Redraw("a coupon dated by the report date is paid after it")
    if not any(cd <= R and sum((t.face if t.side == "BUY" else -t.face) for t in live
                               if t.cusip == c and t.settle < cd) > 0 for c, cd, _ in events):
        raise Redraw("no coupon received in the window")
    if min(t.price for t in trades if t.cusip == A) <= 100:
        raise Redraw("the partly sold bond must be bought and sold at a premium")
    unsettled = [c for c in (A, D) if t3 == R or c == D]
    held = [A, B, C, D]
    book = Book(R, rows, trades, A, sample_mv=rng.sample(held, 2), sample_upl=rng.sample(held, 2),
                unsettled=rng.choice(unsettled))
    answers, routes = service_report(book)
    check = own_report(book)
    variants = {
        "clean-market-value": own_report(book, clean_mv=True),
        "settlement-date-positions": own_report(book, td_as_sd=True),
        "trade-date-positions-for-settled": {k: v for k, v in own_report(book, sd_as_td=True).items()
                                             if k.startswith(("market_value_sd", "face_sd"))},
        "accrued-to-next-business-day": own_report(book, accrued_shift=1),
        "lifo-not-fifo": own_report(book, lifo=True),
        "clean-pnl": own_report(book, clean_pnl=True),
        "no-amortisation": own_report(book, amort="none"),
        "straight-line-amortisation": own_report(book, amort="straight-line"),
        "compounded-within-period": own_report(book, amort="compounded"),
        "accrued-at-trade-date": own_report(book, trade_date_accrued=True),
        "included-cancelled-trade": own_report(book, with_cancelled=True),
    }
    money, face_tol = ab(1.0), ab(0.5)
    sold_face = sold
    outputs = [
        Output("market_value_td", "USD", money, "market value (with accrued interest) of the trade-date positions"),
        Output("market_value_sd", "USD", money,
               "market value (with accrued interest) of the settlement-date positions"),
        Output("accrued_in_market_value", "USD", money, "accrued interest included in market_value_td"),
        *[Output(f"mv_{c}", "USD", money, f"market value (with accrued) of the trade-date position in {c}")
          for c in book.sample_mv],
        Output(f"face_td_{book.unsettled}", "USD face", face_tol, f"trade-date position in {book.unsettled}"),
        Output(f"face_sd_{book.unsettled}", "USD face", face_tol, f"settlement-date position in {book.unsettled}"),
        Output("accrued_bought", "USD", money, "accrued interest paid on all purchases"),
        Output("accrued_sold", "USD", money, "accrued interest received on all sales"),
        Output("coupons_received", "USD", ab(0.01), "coupon interest received"),
        Output("realized_pnl", "USD", money, "realized P&L on sales"),
        Output("unrealized_pnl", "USD", money, "unrealized P&L of the trade-date positions"),
        *[Output(f"unrealized_{c}", "USD", money, f"unrealized P&L of the position in {c}")
          for c in book.sample_upl],
        Output("realized_tax_pnl", "USD", ab(max(2.0, round(5e-6 * sold_face, 2))),
               "realized gain or loss for US federal income tax on sales"),
        Output(f"adjusted_basis_{A}", "per 100 face", ab(0.0005),
               f"adjusted tax basis per 100 face of the open lot(s) of {A} at the report date"),
    ]
    names = [o.name for o in outputs]
    if len(set(names)) != len(names):
        raise Redraw("a sampled output repeats")
    answers = {k: answers[k] for k in names}
    check = {k: check[k] for k in names}
    variants = {v: {k: x for k, x in alt.items() if k in answers} for v, alt in variants.items()}
    files = [DataFile("blotter.csv", blotter_csv(book, rng),
                      "OMS trade blotter export (synthetic trades; header lines start with #)"),
             DataFile(f"fedinvest_{R}.csv", raw(f"fedinvest_{R}.csv.gz"),
                      f"TreasuryDirect FedInvest security prices for {R} (CSV FORMAT download, as published)")]
    question = (
        f"You run the P&L for a Treasury trading account. Produce the account's report as of the close on {R} "
        f"from blotter.csv and the FedInvest price file for {R}. Mark every position at that file's END OF DAY "
        "price. Definitions: cancelled trades are ignored. Trade-date positions include every trade with a trade "
        "date on or before the report date; settlement-date positions only those settled on or before it. Market "
        "value = face x (END OF DAY clean price + accrued interest to the report date) / 100. Accrued interest "
        "bought (sold) is the accrued interest paid on purchases (received on sales) at their settlement dates, "
        "for every trade in the blotter. Coupons received are the coupon payments the account was entitled to, "
        "dated after its first settlement and on or before the report date. Sales relieve lots first-in, "
        "first-out. Realized P&L of a sale = proceeds including the accrued interest received - full cost of the "
        "lots relieved (clean cost + accrued interest paid at their settlement). Unrealized P&L of a trade-date "
        "position = its market value - full cost of its open lots. Coupons are in neither P&L. For US federal "
        "income tax (taxable account, election to amortize bond premium in effect, each security treated as "
        "issued at par, lots relieved first-in, first-out, amortization from each lot's "
        "settlement date): the realized gain or loss on sales, measured at each sale's settlement date with "
        "clean proceeds, and the adjusted basis of the open lot(s) of the partly sold security at the report "
        "date. Give: " + ", ".join(names) + ".")
    return Instance(
        iid, AREA, 4, "bonds.blotter-pnl-analyst",
        instrument={"portfolio": "Treasury trading account (US Treasury notes and bonds)",
                    "files": ["blotter.csv", f"fedinvest_{R}.csv"]},
        market={"report_date": iso(R), "pricing": f"FedInvest END OF DAY price on {R}",
                "tax": "taxable US account; §171 election in effect; FIFO lots",
                "short_first_accrual_period": "for a lot's first accrual period (its settlement date to the next "
                                              "coupon date) use simple interest at the lot's yield over that "
                                              "fraction of a coupon period; the accrued interest paid to the "
                                              "seller is netted against the first coupon received"},
        question=question, outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[f"answers: {VS} measures chained per position (lot open date = trade date; the service settles lots T+1 SIFMA): "
                 + "; ".join(routes) + f"; unsettled purchase: {MV} - clean cost - {AI} at its settlement; "
                 f"each trade's {AI} at its settlement; each sale: {PL} and {TPL} on its FIFO-relieved lots at "
                 f"the sale price and settlement date; the partly sold bond's {ACB}; coupons from the coupon "
                 "schedule",
                 ("check: own exact-fraction FIFO over the blotter, QuantLib accrued interest and cash flows, "
                 "chained.basis_closed_form constant-yield basis (bisection yield to cost)")],
        tracks=["analyst"], files=files,
    )


# ================================================================== B. a bad FedInvest day

BAD_DAY, PREV_DAY = date(2026, 12, 4), date(2026, 12, 3)
BAD_FILE, PREV_FILE = "fedinvest_2026-12-04_as_loaded.csv.gz", "fedinvest_2026-12-03.csv.gz"
# notes that matured on 30 Nov 2026: on the desk's list, gone from FedInvest by 4 Dec
MATURED = {"912828YU8": "T 1 5/8 11/30/26", "91282CDK4": "T 1 1/4 11/30/26", "91282CLY5": "T 4 1/4 11/30/26"}
TENORS = (2, 5, 10)


def fk_price(row: Row | None):
    """FinTekkers: the MDI-183 PriceProto for a FedInvest row (SELL as bid, BUY as ask, END OF DAY
    as mid, a zero side unset), resolved by ledger-models get_price_quote (LM-508). None: no price."""
    if row is None:
        return None
    from fintekkers.models.price.price_pb2 import PriceProto
    from fintekkers.wrappers.models.price import Price
    from fintekkers.wrappers.models.util.serialization import ProtoSerializationUtil as S

    def side(x):
        return S.serialize(Decimal(x)) if Decimal(x) > 0 else None
    proto = PriceProto(bid=side(row.sell), ask=side(row.buy), price=side(row.eod))
    if not any(proto.HasField(f) for f in ("bid", "ask", "price")):
        return None
    q = Price(proto).get_price_quote()
    return float(q.value), q.kind.name


def own_price(row: Row | None, policy: str = "desk"):
    """Check: the desk policy in exact fractions. Variants: other columns."""
    if row is None:
        return None
    buy, sell, eod = (Fraction(x) for x in (row.buy, row.sell, row.eod))
    if policy == "sell-only":
        return (float(sell), "SELL") if sell > 0 else None
    if policy == "buy-else-sell":
        return (float(buy), "BUY") if buy > 0 else ((float(sell), "SELL") if sell > 0 else None)
    if eod > 0:
        return float(eod), "PRICE"
    if buy > 0 and sell > 0:
        return float((buy + sell) / 2), "DERIVED_MID"
    if buy > 0 or sell > 0:
        return float(max(buy, sell)), "ONE_SIDE"
    return None


def years(m: date, settle: date) -> float:
    return (m - settle).days / 365.25


def par_yields(ylds: dict[str, float], mats: dict[str, date], settle: date, nearest=False) -> dict[int, float]:
    out = {}
    pts = sorted((years(mats[c], settle), y) for c, y in ylds.items())
    for T in TENORS:
        lo = max((p for p in pts if p[0] <= T), default=None)
        hi = min((p for p in pts if p[0] > T), default=None)
        if lo is None or hi is None:
            raise Redraw("tenor not bracketed")
        if nearest:
            out[T] = lo[1] if T - lo[0] <= hi[0] - T else hi[1]
        else:
            out[T] = lo[1] + (hi[1] - lo[1]) * (T - lo[0]) / (hi[0] - lo[0])
    return out


def build_bad_day(rng: random.Random, iid: str) -> Instance:
    bad, prev = fedinvest(BAD_FILE), fedinvest(PREV_FILE)
    S4, S3 = bday(BAD_DAY), bday(PREV_DAY)
    notes = [r for r in bad.values() if r.kind in ("MARKET BASED NOTE", "MARKET BASED BOND") and r.cusip in ref()]
    two = [r for r in notes if Decimal(r.buy) > 0 and Decimal(r.sell) > 0 and (r.maturity - S4).days > 200]
    one = [r for r in notes if (Decimal(r.buy) == 0) != (Decimal(r.sell) == 0) and date(2027, 1, 1) <= r.maturity]
    picks = rng.sample(sorted(MATURED), rng.choice([1, 2]))
    listed = [r.cusip for r in rng.sample(one, rng.choice([2, 3]))]
    for T in TENORS:
        below = [r for r in two if T - 0.75 <= years(r.maturity, S4) < T - 0.02]
        above = [r for r in two if T + 0.02 < years(r.maturity, S4) <= T + 0.75]
        listed += [rng.choice(below).cusip, rng.choice(above).cusip]
    pool = [r.cusip for r in two if r.cusip not in listed]
    listed += rng.sample(pool, 15 - len(listed) - len(picks))
    if len(set(listed)) != len(listed):
        raise Redraw("duplicate pick")
    desk = listed + picks
    rng.shuffle(desk)

    def run(day_rows, settle, pricer, valuer):
        prices, ylds, kinds = {}, {}, {}
        for c in desk:
            q = pricer(day_rows.get(c))
            if q is None:
                continue
            prices[c], kinds[c] = q
            ylds[c] = valuer(day_rows[c], settle, q[0])
        return prices, ylds, kinds

    def vs_y(row, settle, px):
        return 100 * fk.measure(vs_value(vreq(row, settle, px, 1_000_000, [YTM])), YTM)

    def ql_y(row, settle, px):
        return 100 * ql_yield(ql_bond(row.coupon, row.maturity, settle, "act/act-icma"), px, settle, "act/act-icma")

    def report(day_prices, day_y, prev_y, kinds, settle4=S4, settle3=S3, nearest=False):
        coupon = {c: y for c, y in day_y.items() if years(bad[c].maturity, settle4) > 1}
        coupon3 = {c: y for c, y in prev_y.items() if years(prev[c].maturity, settle3) > 1}
        mats = {c: bad[c].maturity for c in desk if c in bad}
        p4, p3 = par_yields(coupon, mats, settle4, nearest), par_yields(coupon3, mats, settle3, nearest)
        out = {"n_flagged": float(len(desk) - len(day_prices)),
               "n_single_side": float(sum(k in ("BID", "ASK", "ONE_SIDE") for k in kinds.values()))}
        for c in sample_px:
            out[f"price_{c}"] = day_prices[c]
        for c in sample_y:
            out[f"yield_{c}"] = day_y[c]
        for T in TENORS:
            out[f"par_{T}y"] = p4[T]
            out[f"par_{T}y_change"] = (p4[T] - p3[T]) * 100
        return out

    single = [c for c in desk if c in bad and (Decimal(bad[c].buy) == 0) != (Decimal(bad[c].sell) == 0)]
    mids = [c for c in desk if c in bad and c not in single]
    sample_px = rng.sample(single, 1) + rng.sample(mids, 2)
    long_mids = [c for c in mids if (bad[c].maturity - S4).days > 200]
    sample_y = rng.sample(long_mids, 3)
    pa, ya, ka = run(bad, S4, fk_price, vs_y)
    _, y3a, _ = run(prev, S3, fk_price, vs_y)
    answers = report(pa, ya, y3a, ka)
    pc, yc, kc = run(bad, S4, own_price, ql_y)
    _, y3c, _ = run(prev, S3, own_price, ql_y)
    check = report(pc, yc, y3c, kc)

    def with_prices(pricer, settle4=S4, settle3=S3, prev_pricer=own_price, nearest=False):
        p, y, k = run(bad, settle4, pricer, ql_y)
        _, y3, _ = run(prev, settle3, prev_pricer, ql_y)
        return report(p, y, y3, k, settle4, settle3, nearest)

    stale = {c: prev[c] for c in desk if c in bad and c in prev}
    variants = {
        "eod-carried-forward": with_prices(lambda r: own_price(stale.get(r.cusip)) if r else None),
        "sell-column-only": with_prices(lambda r: own_price(r, "sell-only"),
                                        prev_pricer=lambda r: own_price(r, "sell-only")),
        "buy-column-else-sell": with_prices(lambda r: own_price(r, "buy-else-sell"),
                                            prev_pricer=lambda r: own_price(r, "buy-else-sell")),
        "settle-T+0": with_prices(own_price, BAD_DAY, PREV_DAY),
        "par-nearest-not-interpolated": with_prices(own_price, nearest=True),
    }
    variants["single-side-counted-as-flagged"] = {"n_flagged": check["n_flagged"] + check["n_single_side"]}
    variants["eod-carried-forward"]["n_single_side"] = 0.0
    outputs = [
        Output("n_flagged", "count", ab(0.5), "securities on the list with no usable price on the report date"),
        Output("n_single_side", "count", ab(0.5), "securities priced from a single quoted side"),
        *[Output(f"price_{c}", "per 100 face", ab(1e-5), f"clean price chosen for {c} on {BAD_DAY}")
          for c in sample_px],
        *[Output(f"yield_{c}", "%", bp(0.1), f"yield to maturity of {c} on {BAD_DAY}") for c in sample_y],
        *[Output(f"par_{T}y", "%", bp(0.1), f"simple par yield at {T} years on {BAD_DAY}") for T in TENORS],
        *[Output(f"par_{T}y_change", "bp", ab(0.1), f"change in the {T}-year par yield from {PREV_DAY}")
          for T in TENORS],
    ]
    names = [o.name for o in outputs]
    answers = {k: answers[k] for k in names}
    check = {k: check[k] for k in names}
    desk_list = [{"cusip": c, "security": MATURED.get(c) or ticker(bad[c])} for c in desk]
    files = [DataFile(f"fedinvest_{BAD_DAY}.csv", raw(BAD_FILE),
                      f"TreasuryDirect FedInvest security prices for {BAD_DAY} (CSV FORMAT download, as loaded)"),
             DataFile(f"fedinvest_{PREV_DAY}.csv", raw(PREV_FILE),
                      f"TreasuryDirect FedInvest security prices for {PREV_DAY} (CSV FORMAT download)")]
    question = (
        f"FedInvest's file for {BAD_DAY} came in without END OF DAY prices. Build the desk's clean price set for "
        f"its watch list of {len(desk)} Treasuries for {BAD_DAY} under the desk's price policy (a desk rule, not a "
        "market convention): use END OF DAY when it is present; else the midpoint of BUY and SELL when both are "
        "quoted; else the one side that is quoted; else flag the security as having no usable price (this "
        "includes a security missing from the file). A price of 0 in the file means not quoted. Then compute "
        "each priced security's yield to maturity for regular settlement on the price date, and the desk's "
        "simple par yield at 2, 5 and 10 years: for tenor T, take the priced securities on the list maturing more "
        "than one year after settlement, the nearest with time to maturity at or below T and the nearest above "
        "it (time to maturity = actual days from settlement to maturity / 365.25), and interpolate their yields "
        f"linearly in time to maturity. Do the same for {PREV_DAY} from its file (same list, same policy) and "
        "report the change in each par yield in basis points (report day minus previous day). Give: "
        + ", ".join(names) + ".")
    return Instance(
        iid, AREA, 4, "bonds.fedinvest-bad-day-analyst",
        instrument={"watch_list": desk_list},
        market={"report_date": iso(BAD_DAY), "previous_day": iso(PREV_DAY),
                "files": [f.name for f in files]},
        question=question, outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[("answers: FinTekkers MDI-183 price rule (SELL as bid, BUY as ask, END OF DAY as mid, zero sides "
                 "unset) resolved by ledger-models Price.get_price_quote (LM-508); "
                 f"{VS} {YTM} at T+1 SIFMA settlement; par yields interpolated from those yields"),
                 ("check: plain-Python policy in exact fractions; QuantLib FixedRateBond yields "
                 "(ActualActual ISMA, semiannual compounding)")],
        tracks=["analyst"], files=files,
    )


TEMPLATES = [
    register(Template("bonds.blotter-pnl-analyst", AREA, 4, retrying(build_blotter),
                      "trade blotter + FedInvest file -> positions, market value, P&L, tax P&L")),
    register(Template("bonds.fedinvest-bad-day-analyst", AREA, 4, retrying(build_bad_day),
                      "FedInvest day without END OF DAY -> clean price set, yields, par yields")),
]
