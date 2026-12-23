"""Fed P&L analyst template (analyst track only, level 4): the profit and loss of the Federal Reserve's
Treasury portfolio over a window of months or years, from raw public files.

``bonds.fed-pnl-analyst``: the model gets SOMA's weekly Treasury holdings for the window, the NY Fed's
outright operation results, FiscalData's auction records, FedInvest prices on the two window ends and
BLS CPI-U, and reports the market value at both ends, the total result and its four parts: interest,
maturities, sales and change in market value. FRNs and mortgage-backed securities are left out. It
ships only as the published practice windows (data/fed_pnl/practice_windows.json, generate.py
`practice`); a scored draw (build) never lands on one of them.

Raw sources (frozen in ``valuation_bench/data/fed_pnl`` by scripts/freeze_fed_pnl.py, 23 Dec 2026):

- NY Fed Markets API ``/api/soma/tsy/get/asof/<date>.json``: every weekly as-of date, December 2010 to
  January 2026, one reply per line (``soma_tsy_weekly_2010_2025.jsonl.xz``).
- NY Fed Markets API ``/api/tsy/all/results/details/search.json``: outright Treasury purchases and sales,
  one reply per year 2010-2025. A bill operation's "price" is a discount rate; before 12 Nov 2010 the
  prices are ``NA`` (a window needing one is redrawn). One later result has no price (912828SV3 on 1 Oct
  2012): FedInvest's end of day price on the operation date stands in, and the task ships that file.
- FiscalData ``auctions_query``: the auction rows of every security SOMA held or traded, which carry
  SOMA's add-ons at auction (``soma_accepted``, at the auction price) and each TIPS's reference CPI on
  its dated date.
- TreasuryDirect FedInvest ``securityprice.csv``: the last SOMA as-of date of each month with prices,
  December 2010 to December 2025, and 31 December (or the last day before it with prices) each year.
- BLS Public Data API v2, CUUR0000SA0 (CPI-U, not seasonally adjusted), 2009 on, as served (October
  2025 is a dash: BLS never published it).

The book changes only by events, and the weekly files confirm it: from one as-of date to the next each
CUSIP's par moves by exactly its operations (by settlement date), its auction add-ons (by issue date)
and its maturity. On 2010-2025 that holds for every week but a few hundred dollars of rounding in
one note's feed rows in 2011-12 (NOISE).

Definitions (stated in the question in words; they make the four parts add up to the total):

- market value: FedInvest End of Day clean price (real, for a TIPS) plus accrued interest, on
  inflation-adjusted principal (par times the index ratio) for a TIPS. Prices at a window end come from
  the FedInvest file for that date (for 31 December: the last day on or before it with prices).
- total = end market value - start market value + cash received (coupons, principal repaid, sale
  proceeds with accrued) - cash paid (purchases and add-ons with accrued).
- cost: weighted-average cost per CUSIP, excluding accrued interest (accrued paid at purchase comes out
  of interest), on inflation-adjusted principal for a TIPS (real price x index ratio on settlement),
  accreted by par x the change in the index ratio while held. A holding at the start costs its start
  clean value. Purchase-price order: the NY Fed operation's weighted average accepted price (a bill's
  from its discount rate, 100 x (1 - d x days / 360)), else the auction price for an add-on (a TIPS's
  unadjusted price), else, for the opening book, the start FedInvest price.
- interest = coupons + accrued at the end - accrued at the start + accrued received in sales - accrued
  paid in purchases + TIPS accretion.
- maturities = principal repaid (a TIPS: par x max(index ratio, 1)) - cost of what matured.
- sales = clean sale proceeds - cost of what was sold.
- change in market value = end clean value - end cost.
- same-day events: coupons, then maturities, then add-ons, then purchases, then sales.

Two calculations, each from the raw files and sharing no cost code:

1. ``replay`` (answers): walks the events in date order, keeping par and dollar cost per CUSIP and a
   cash ledger; market values by ``soma_analyst.own_line`` (our act/act accrual, chained.index_ratio).
2. ``identity`` (check): positions from the weekly holdings files (each week's par change matched to the
   event files), coupon dates and accrued interest from QuantLib, index ratios from
   ``regime_analyst.ref_cpi`` in exact fractions. The total is the cash identity above. TIPS accretion is
   telescoped: q_end R_end - q_0 R_0 - sum(bought q R) + sum(sold q R) + sum(matured q R). Cost is in
   closed form: let u be a CUSIP's cost per unit of par less its index ratio (R = 1 for nominals). u
   changes only at purchases, never at sales or with inflation, so splitting the history at each
   purchase j (premium x_j = R_j (P_j / 100 - 1), par dq_j; the opening book is purchase 0) and letting
   s_l be the share of par that survives the sales between purchases l - 1 and l, the cost after
   purchase k is the surviving-par weighted average u_k = sum_j x_j dq_j S_k / S_j / sum_j dq_j S_k / S_j
   with S the cumulative product of s (numpy, per segment between full liquidations). A sale or
   maturity at t then takes q (u_k + R_t) out of cost.

Variants (replay under one wrong rule each; the grader names the mistake): ``bill-discount-as-price``
(a bill operation's discount rate taken as its price), ``missed-inflation-accretion`` (TIPS principal
not accreted), ``missed-coupons-or-maturities`` (no coupons or principal received), ``par-as-cost``.
A variant's total is the sum of its parts, as a model making that mistake would report.
"""
from __future__ import annotations

import gzip
import io
import itertools
import json
import lzma
import random
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from functools import cache, cached_property
from pathlib import Path

import numpy as np
import QuantLib as ql

from ..core import DataFile, Disagreement, Instance, Output, Template, Tolerance, register
from . import soma_analyst as S
from .bonds import Bond, Redraw, coupon_dates, iso, keep_distinct, qd, retrying
from .chained import index_ratio
from .regime_analyst import appendix_b_fill, r5, ref_cpi

AREA = "bonds"
NAME = "bonds.fed-pnl-analyst"
DATA = Path(__file__).resolve().parents[1] / "data" / "fed_pnl"
KINDS = {"Bills": "bill", "NotesBonds": "nb", "TIPS": "tips"}  # FRNs left out; MBS are not in this feed
NA_PRICES_BEFORE = date(2010, 11, 12)  # NY Fed operation results carry no prices before this date
NOISE = 1_000.0  # par a weekly file may differ from the events by (feed rounding), in USD
PRICE_COL = S.EOD
ORDER = {"coupon": 0, "maturity": 1, "auction": 2, "purchase": 3, "sale": 4}
LIMITS_LONG = {"max_calls": 40, "timeout_s": 3600, "sandbox_s": 300}
LIMITS_SHORT = {"max_calls": 24, "timeout_s": 1800, "sandbox_s": 120}
LONG_DAYS = 3 * 365  # windows longer than this get LIMITS_LONG
TOL = Tolerance("relative", 1e-4, floor=5e6)
PARTS = ("interest", "maturities", "sales", "change_in_market_value")
OUTPUTS = ("market_value_start", "market_value_end", "total_result", *PARTS)

# file names in a task folder
F_HOLDINGS = "soma_tsy_holdings_weekly.jsonl.gz"
F_OPS = "nyfed_tsy_operations.json.gz"
F_AUCTIONS = "fiscaldata_auctions.json.gz"
F_CPI = "bls_cpi_u_CUUR0000SA0.json"


def f_prices(d: date) -> str:
    return f"fedinvest_securityprice_{iso(d)}.csv"


@dataclass(frozen=True)
class Window:
    start: date
    end: date
    id: str = ""


@dataclass(frozen=True)
class Sec:
    cusip: str
    kind: str  # bill | nb | tips
    coupon: float  # % a year (0 for bills)
    maturity: date
    base_cpi: str | None = None  # TIPS: FiscalData ref_cpi_on_dated_date, as published


@dataclass(frozen=True)
class Event:
    day: date
    kind: str  # one of ORDER
    cusip: str
    par: float = 0.0  # positive
    quote: float | None = None  # clean price per 100 (real, for a TIPS); a bill operation: its discount rate
    bill_rate: bool = False  # `quote` is a bill discount rate (a NY Fed bill operation)
    trade: date | None = None  # a NY Fed operation's date


@dataclass
class Parts:
    market_value_start: float
    market_value_end: float
    total_result: float
    interest: float
    maturities: float
    sales: float
    change_in_market_value: float
    end_par: dict[str, float] = field(default_factory=dict)

    def answers(self) -> dict[str, float]:
        return {k: getattr(self, k) for k in OUTPUTS}

    def parts_sum(self) -> float:
        return sum(getattr(self, k) for k in PARTS)


def bill_price(rate_pct: float, settle: date, maturity: date) -> float:
    """A bill's price per 100 from its discount rate (%), actual/360 to maturity."""
    return 100 * (1 - rate_pct / 100 * (maturity - settle).days / 360)


def keep_treasuries(rows: list[dict]) -> list[dict]:
    """Bills, notes and bonds and TIPS only: FRN (and any MBS) rows are left out."""
    return [r for r in rows if r.get("securityType") in KINDS]


def _quote(x: dict) -> float | None:
    v = x.get("weightedAvgAccptPrice")
    return None if v in (None, "", "NA") else float(v)


def _num(v) -> float:
    return 0.0 if v in (None, "", "null") else float(v)


def base_cpi(sec: Sec) -> str:
    if sec.base_cpi is None:
        raise Redraw(f"{sec.cusip}: no reference CPI on its dated date in the auction files")
    return sec.base_cpi


# ================================================================== the raw files

class Source:
    """The raw files a calculation reads: the frozen copy (frozen()) or a task's own folder (task_folder())."""

    def __init__(self, weekly: list[dict], ops: list[dict], auction_rows: list[dict], fedinvest: dict[date, str],
                 bls: list[dict]):
        self.weekly = {date.fromisoformat(r["soma"]["holdings"][0]["asOfDate"]): r for r in weekly
                       if r["soma"]["holdings"]}
        self.ops = ops
        self.auction_rows = auction_rows
        self.fedinvest = fedinvest
        self.bls = bls
        self._held: dict[date, dict] = {}
        self._px: dict[date, dict] = {}

    # ---------------------------------------------------------------- loading
    @staticmethod
    def frozen() -> Source:
        return _frozen()

    @classmethod
    def task_folder(cls, folder: Path) -> Source:
        folder = Path(folder)
        weekly = [json.loads(ln) for ln in gzip.decompress((folder / F_HOLDINGS).read_bytes()).splitlines()]
        ops = json.loads(gzip.decompress((folder / F_OPS).read_bytes()))["treasury"]["auctions"]
        rows = json.loads(gzip.decompress((folder / F_AUCTIONS).read_bytes()))["data"]
        fi = {date.fromisoformat(p.name[len("fedinvest_securityprice_"):-4]): p.read_text(encoding="latin-1")
              for p in sorted(folder.glob("fedinvest_securityprice_*.csv"))}
        bls = json.loads((folder / F_CPI).read_text())["Results"]["series"][0]["data"]
        return cls(weekly, ops, rows, fi, bls)

    # ---------------------------------------------------------------- holdings
    def dates(self) -> list[date]:
        return sorted(self.weekly)

    def snapshot_on_or_before(self, d: date) -> date:
        ds = self.dates()
        i = bisect_right(ds, d)
        if i == 0:
            raise Redraw(f"no holdings file on or before {d}")
        return ds[i - 1]

    def holdings(self, d: date) -> dict[str, dict]:
        """SOMA's Treasury rows (bills, notes and bonds, TIPS) on as-of date `d`, by CUSIP."""
        if d not in self._held:
            self._held[d] = {r["cusip"]: r for r in keep_treasuries(self.weekly[d]["soma"]["holdings"])}
        return self._held[d]

    @cached_property
    def secs(self) -> dict[str, Sec]:
        """Each security's terms, from the holdings rows (and FiscalData for any never in them)."""
        tips_base = {}
        for r in self.auction_rows:
            if r["inflation_index_security"] == "Yes" and r["ref_cpi_on_dated_date"] not in ("null", ""):
                tips_base.setdefault(r["cusip"], r["ref_cpi_on_dated_date"])
        out = {}
        for d in self.dates():
            for c, r in self.holdings(d).items():
                if c not in out:
                    k = KINDS[r["securityType"]]
                    out[c] = Sec(c, k, _num(r["coupon"]), date.fromisoformat(r["maturityDate"]),
                                 tips_base.get(c) if k == "tips" else None)
        for r in self.auction_rows:
            c = r["cusip"]
            if c in out or r["floating_rate"] == "Yes":
                continue
            k = "tips" if r["inflation_index_security"] == "Yes" else "bill" if r["security_type"] == "Bill" else "nb"
            out[c] = Sec(c, k, _num(r["int_rate"]), date.fromisoformat(r["maturity_date"]), tips_base.get(c))
        return out

    # ---------------------------------------------------------------- events
    def operations(self, a: date, b: date) -> list[Event]:
        """NY Fed outright purchases and sales of bills, notes and bonds and TIPS settling in (a, b]."""
        out = []
        for o in self.ops:
            kind = o["operationType"]
            if "FRN" in kind or "Agency" in kind:
                continue
            settle = date.fromisoformat(o["settlementDate"])
            if not a < settle <= b:
                continue
            side = "purchase" if o["operationDirection"] == "P" else "sale"
            for x in o["details"]:
                par = _num(x.get("parAmountAccepted"))
                if par:
                    out.append(Event(settle, side, x["cusip"], par, _quote(x), bill_rate="Bill" in kind,
                                     trade=date.fromisoformat(o["operationDate"])))
        return out

    def unpriced(self, a: date, b: date) -> list[date]:
        """Dates of operations settling in (a, b] that bought or sold a security with no published price."""
        return sorted({e.trade for e in self.operations(a, b) if e.quote is None})

    def fallback_price(self, e: Event) -> float:
        """An operation published without a price: FedInvest's end of day price on its date. NY Fed
        results before 12 Nov 2010 carry no prices at all, so a window needing one is redrawn."""
        if e.trade < NA_PRICES_BEFORE or e.trade not in self.fedinvest:
            raise Redraw(f"{e.cusip} {e.kind} on {e.trade}: no price published (NY Fed results before "
                         f"{NA_PRICES_BEFORE} are NA) and no FedInvest file for the day")
        return float(self.prices(e.trade)[e.cusip][PRICE_COL])

    def add_ons(self, a: date, b: date) -> list[Event]:
        """SOMA's add-ons at Treasury auctions (not FRNs) issued in (a, b], at the auction price."""
        out = []
        for r in self.auction_rows:
            if r["floating_rate"] == "Yes" or _num(r["soma_accepted"]) <= 0:
                continue
            issue = date.fromisoformat(r["issue_date"])
            if a < issue <= b:
                tips = r["inflation_index_security"] == "Yes"
                px = r["unadj_price"] if tips and r["unadj_price"] not in ("null", "") else r["price_per100"]
                out.append(Event(issue, "auction", r["cusip"], _num(r["soma_accepted"]), float(px)))
        return out

    # ---------------------------------------------------------------- prices and CPI
    def price_date(self, d: date) -> date:
        """The FedInvest file valuing `d`: `d`'s own, else the last one before it within a week."""
        ds = sorted(x for x in self.fedinvest if d - timedelta(7) < x <= d)
        if not ds:
            raise Redraw(f"no FedInvest prices for {d}")
        return ds[-1]

    def prices(self, d: date) -> dict[str, list[str]]:
        if d not in self._px:
            self._px[d] = S.price_table(self.fedinvest[d])
        return self._px[d]

    @cached_property
    def cpi_published(self) -> dict[tuple[int, int], Decimal]:
        """CPI-U by month as BLS published it, a month it never published filled by Treasury's rule
        (31 CFR 356 App. B, as regime_analyst)."""
        raw = {(int(r["year"]), int(r["period"][1:])): None if r["value"].strip() == "-" else Decimal(r["value"])
               for r in self.bls if r["period"].startswith("M") and r["period"] != "M13"}
        return appendix_b_fill(raw)

    @cached_property
    def cpi_float(self) -> dict[tuple[int, int], float]:
        return {k: float(v) for k, v in self.cpi_published.items()}


@cache
def _frozen() -> Source:
    weekly = [json.loads(ln) for ln in lzma.decompress((DATA / "soma_tsy_weekly_2010_2025.jsonl.xz").read_bytes())
              .splitlines()]
    ops = [o for ln in lzma.decompress((DATA / "nyfed_tsy_operations_2010_2025.jsonl.xz").read_bytes()).splitlines()
           for o in json.loads(ln).get("treasury", {}).get("auctions", [])]
    rows = json.loads(lzma.decompress((DATA / "fiscaldata_auctions_query.json.xz").read_bytes()))["data"]
    fi = {date.fromisoformat(p.name[len("fedinvest_"):-7]): gzip.decompress(p.read_bytes()).decode("latin-1")
          for p in sorted(DATA.glob("fedinvest_*.csv.gz"))}
    bls = [r for p in sorted(DATA.glob("bls_api_CUUR0000SA0_*.json"))
           for r in json.loads(p.read_text())["Results"]["series"][0]["data"]]
    return Source(weekly, ops, rows, fi, bls)


def window_dates(src: Source | None = None) -> list[date]:
    """Dates a task window may start or end on: SOMA as-of dates with their own FedInvest file."""
    src = src or Source.frozen()
    return [d for d in src.dates() if d in src.fedinvest]


@cache
def practice_windows() -> tuple[Window, ...]:
    doc = json.loads((DATA / "practice_windows.json").read_text())
    return tuple(Window(date.fromisoformat(w["start"]), date.fromisoformat(w["end"]), w["id"])
                 for w in doc["windows"])


def is_practice(w: Window) -> bool:
    return any((w.start, w.end) == (p.start, p.end) for p in practice_windows())


# ================================================================== the events of a window

def events(src: Source, a: date, b: date, held: set[str]) -> list[Event]:
    """Every event in (a, b] for the CUSIPs `held` at `a` or traded in the window, in processing order."""
    evs = src.operations(a, b) + src.add_ons(a, b)
    cusips = set(held) | {e.cusip for e in evs}
    for c in sorted(cusips):
        sec = src.secs.get(c)
        if sec is None:
            raise Redraw(f"{c}: no terms in the holdings or auction files")
        if a < sec.maturity <= b:
            evs.append(Event(sec.maturity, "maturity", c))
        if sec.kind != "bill":
            evs += [Event(d, "coupon", c) for d in coupon_dates(sec.maturity, 2, a)[1:] if a < d <= b]
    return sorted(evs, key=lambda e: (e.day, ORDER[e.kind], e.cusip))


def roll(src: Source, snap: date, d: date) -> dict[str, float]:
    """Par by CUSIP on `d`: the holdings file of `snap` (on or before `d`) moved on by the events."""
    pos = {c: float(r["parValue"]) for c, r in src.holdings(snap).items()}
    for e in events(src, snap, d, set(pos)):
        if e.kind == "maturity":
            pos.pop(e.cusip, None)
        elif e.kind in ("auction", "purchase"):
            pos[e.cusip] = pos.get(e.cusip, 0.0) + e.par
        elif e.kind == "sale":
            pos[e.cusip] = pos.get(e.cusip, 0.0) - e.par
    return {c: q for c, q in pos.items() if q > NOISE}


# ================================================================== calculation 1: the event replay

@dataclass(frozen=True)
class Conv:
    """The right rules by default; each variant flips one."""

    bill_discount_as_price: bool = False
    inflation_accretion: bool = True
    coupons_and_maturities: bool = True
    par_as_cost: bool = False


class _Replay:
    """Per-CUSIP par and dollar cost (clean, on inflation-adjusted principal) along the events."""

    def __init__(self, src: Source, conv: Conv):
        self.src, self.conv = src, conv
        self.q: dict[str, float] = {}
        self.cost: dict[str, float] = {}
        self.ratio_at: dict[str, float] = {}
        self.cash_in = self.cash_out = 0.0
        self.coupons = self.ai_paid = self.ai_received = self.accretion = 0.0
        self.maturities = self.sales = 0.0

    def ratio(self, c: str, d: date) -> float:
        sec = self.src.secs[c]
        return index_ratio(d, self.src.cpi_float, float(base_cpi(sec))) if sec.kind == "tips" else 1.0

    def accrued(self, c: str, d: date) -> float:
        sec = self.src.secs[c]
        return 0.0 if sec.kind == "bill" else Bond(sec.coupon, sec.maturity, d, "act/act-icma").accrued

    def accrete(self, c: str, d: date) -> float:
        """TIPS: move the cost to `d`'s index ratio; returns that ratio."""
        r = self.ratio(c, d)
        if c in self.ratio_at and self.src.secs[c].kind == "tips" and self.conv.inflation_accretion:
            a = self.q.get(c, 0.0) * (r - self.ratio_at[c])
            self.cost[c] = self.cost.get(c, 0.0) + a
            self.accretion += a
        self.ratio_at[c] = r
        return r

    def price(self, e: Event) -> float:
        if e.quote is None:
            return self.src.fallback_price(e)
        if e.bill_rate and not self.conv.bill_discount_as_price:
            return bill_price(e.quote, e.day, self.src.secs[e.cusip].maturity)
        return e.quote

    def apply(self, e: Event) -> None:
        c, sec = e.cusip, self.src.secs[e.cusip]
        r = self.accrete(c, e.day)
        q = self.q.get(c, 0.0)
        if e.kind == "coupon":
            if q > 0 and self.conv.coupons_and_maturities:
                cash = q * r * sec.coupon / 2 / 100
                self.coupons += cash
                self.cash_in += cash
        elif e.kind == "maturity":
            if q > 0:
                paid = q * (max(r, 1.0) if sec.kind == "tips" else 1.0) if self.conv.coupons_and_maturities else 0.0
                self.maturities += paid - self.cost.get(c, 0.0)
                self.cash_in += paid
            self.q.pop(c, None)
            self.cost.pop(c, None)
        elif e.kind in ("auction", "purchase"):
            p, ai = self.price(e), self.accrued(c, e.day)
            self.cash_out += e.par * r * (p + ai) / 100
            self.ai_paid += e.par * r * ai / 100
            self.q[c] = q + e.par
            self.cost[c] = self.cost.get(c, 0.0) + e.par * r * (100.0 if self.conv.par_as_cost else p) / 100
        else:  # sale
            if e.par > q + NOISE:
                raise Redraw(f"{c}: sold {e.par} on {e.day} holding {q}")
            p, ai = self.price(e), self.accrued(c, e.day)
            out = self.cost.get(c, 0.0) * min(1.0, e.par / q) if q > 0 else 0.0
            self.sales += e.par * r * p / 100 - out
            self.ai_received += e.par * r * ai / 100
            self.cash_in += e.par * r * (p + ai) / 100
            self.q[c] = max(0.0, q - e.par)
            self.cost[c] = self.cost.get(c, 0.0) - out

    def value(self, d: date, px: dict) -> tuple[float, float, float]:
        """(market value, accrued, clean value) of the book on `d` at price table `px`, by own_line."""
        mv = ai = 0.0
        for c, q in self.q.items():
            if q <= 0:
                continue
            sec = self.src.secs[c]
            if c not in px:
                raise Redraw(f"{c}: no FedInvest price for {d}")
            row = {"cusip": c, "parValue": q, "maturityDate": iso(sec.maturity), "coupon": str(sec.coupon),
                   "securityType": {"bill": "Bills", "nb": "NotesBonds", "tips": "TIPS"}[sec.kind]}
            line = S.own_line(d, row, S.Conv(col=PRICE_COL), need_md=False, px=px, cpis=self.src.cpi_float,
                              base_cpi=float(base_cpi(sec)) if sec.kind == "tips" else None)
            mv += line["mv"]
            ai += line["ai"]
        return mv, ai, mv - ai


def replay(w: Window, conv: Conv = Conv(), src: Source | None = None) -> Parts:
    """Calculation 1: the window's events in order, weighted-average cost per CUSIP, a cash ledger."""
    src = src or Source.frozen()
    snap = src.snapshot_on_or_before(w.start)
    pos = roll(src, snap, w.start) if snap < w.start else {c: float(r["parValue"]) for c, r in
                                                            src.holdings(snap).items()}
    rp = _Replay(src, conv)
    px0 = src.prices(src.price_date(w.start))
    for c, q in pos.items():
        rp.q[c] = q
        r = rp.accrete(c, w.start)
        if c not in px0:
            raise Redraw(f"{c}: no FedInvest price for {w.start}")
        clean = 100.0 if conv.par_as_cost else float(px0[c][PRICE_COL])
        rp.cost[c] = q * r * clean / 100
    mv0, ai0, _ = rp.value(w.start, px0)
    for e in events(src, w.start, w.end, set(pos)):
        rp.apply(e)
    for c in list(rp.q):
        rp.accrete(c, w.end)
    mv1, ai1, clean1 = rp.value(w.end, src.prices(src.price_date(w.end)))
    if w.end in src.weekly:
        held = {c: float(r["parValue"]) for c, r in src.holdings(w.end).items()}
        for c in set(held) | set(rp.q):
            if abs(held.get(c, 0.0) - rp.q.get(c, 0.0)) > NOISE:
                raise Redraw(f"{c}: the events leave {rp.q.get(c, 0.0)} on {w.end}, the holdings file {held.get(c)}")
    interest = rp.coupons + ai1 - ai0 + rp.ai_received - rp.ai_paid + rp.accretion
    return Parts(mv0, mv1, mv1 - mv0 + rp.cash_in - rp.cash_out, interest, rp.maturities, rp.sales,
                 clean1 - sum(rp.cost.get(c, 0.0) for c, q in rp.q.items() if q > 0),
                 end_par={c: q for c, q in rp.q.items() if q > 0})


# ================================================================== calculation 2: the cash identity

def ql_schedule(mat: date, before: date) -> ql.Schedule:
    """QuantLib's semiannual schedule back from maturity, starting a whole number of years before `before`."""
    eom = mat == (date(mat.year + mat.month // 12, mat.month % 12 + 1, 1) - timedelta(1))
    start = qd(mat) - ql.Period(mat.year - before.year + 1, ql.Years)
    return ql.Schedule(start, qd(mat), ql.Period(ql.Semiannual), ql.NullCalendar(), ql.Unadjusted, ql.Unadjusted,
                       ql.DateGeneration.Backward, eom)


class _QL:
    """QuantLib accrued interest and coupon dates, exact-fraction index ratios."""

    def __init__(self, src: Source, first: date):
        self.src, self.first = src, first
        self.bonds: dict[str, ql.FixedRateBond] = {}
        self._ratio: dict[tuple[str, date], float] = {}

    def bond(self, c: str) -> ql.FixedRateBond:
        if c not in self.bonds:
            sec = self.src.secs[c]
            sch = ql_schedule(sec.maturity, self.first)
            self.bonds[c] = ql.FixedRateBond(0, 100.0, sch, [sec.coupon / 100],
                                             ql.ActualActual(ql.ActualActual.ISMA, sch))
        return self.bonds[c]

    def accrued(self, c: str, d: date) -> float:
        return 0.0 if self.src.secs[c].kind == "bill" else self.bond(c).accruedAmount(qd(d))

    def coupon_days(self, c: str, a: date, b: date) -> list[date]:
        if self.src.secs[c].kind == "bill":
            return []
        sch = ql_schedule(self.src.secs[c].maturity, a)
        return [date(x.year(), x.month(), x.dayOfMonth()) for x in list(sch)[1:] if qd(a) < x <= qd(b)]

    def ratio(self, c: str, d: date) -> float:
        sec = self.src.secs[c]
        if sec.kind != "tips":
            return 1.0
        if (c, d) not in self._ratio:
            self._ratio[(c, d)] = float(r5(ref_cpi(d, self.src.cpi_published) / Fraction(base_cpi(sec))))
        return self._ratio[(c, d)]

    def value(self, d: date, par: dict[str, float]) -> tuple[float, float]:
        """(market value, clean value) of `par` on `d` at `d`'s FedInvest price."""
        px = self.src.prices(self.src.price_date(d))
        mv = clean = 0.0
        for c, q in par.items():
            if c not in px:
                raise Redraw(f"{c}: no FedInvest price for {d}")
            r, p = self.ratio(c, d), float(px[c][PRICE_COL])
            clean += q * r * p / 100
            mv += q * r * (p + self.accrued(c, d)) / 100
        return mv, clean


def matched_flows(src: Source, w: Window) -> tuple[dict[str, float], dict[str, list[Event]]]:
    """Par on the start date and each CUSIP's par-changing events, from the weekly holdings files:
    every week's change must be its events'. Raises Redraw on a change the events do not explain."""
    if w.start not in src.weekly or w.end not in src.weekly:
        raise ValueError(f"identity needs holdings files on both window ends, not {w.start} and {w.end}")
    weeks = [d for d in src.dates() if w.start <= d <= w.end]
    start = {c: float(r["parValue"]) for c, r in src.holdings(w.start).items()}
    flows: dict[str, list[Event]] = defaultdict(list)
    by_week: dict[date, list[Event]] = defaultdict(list)
    for e in src.operations(w.start, w.end) + src.add_ons(w.start, w.end):
        by_week[weeks[bisect_right(weeks, e.day - timedelta(1))]].append(e)  # the first as-of date on or after it
    for a, b in itertools.pairwise(weeks):
        h1, h2 = src.holdings(a), src.holdings(b)
        delta: dict[str, float] = defaultdict(float)
        for e in by_week[b]:
            delta[e.cusip] += e.par if e.kind != "sale" else -e.par
            flows[e.cusip].append(e)
        for c in set(h1) | set(h2) | set(delta):
            q1 = float(h1[c]["parValue"]) if c in h1 else 0.0
            q2 = float(h2[c]["parValue"]) if c in h2 else 0.0
            mat = src.secs[c].maturity if c in src.secs else None
            want = 0.0 if mat is not None and a < mat <= b else q1 + delta.get(c, 0.0)
            if abs(want - q2) > NOISE:
                raise Redraw(f"{c}: par {q1} on {a} to {q2} on {b}, events explain {want}")
            if mat is not None and a < mat <= b and (q1 or delta.get(c)):
                flows[c].append(Event(mat, "maturity", c))
    for evs in flows.values():
        evs.sort(key=lambda e: (e.day, ORDER[e.kind]))
    return start, flows


def _surviving_average(dq: np.ndarray, x: np.ndarray, s: np.ndarray) -> np.ndarray:
    """u_k = sum_j x_j dq_j S_k/S_j over sum_j dq_j S_k/S_j, S = cumprod(s): purchases j <= k, s the share
    of par surviving the sales before each purchase (0: the position was sold out, which restarts S)."""
    u = np.empty(len(dq))
    starts = [0, *[i for i in range(1, len(s)) if s[i] == 0], len(s)]
    for a, b in itertools.pairwise(starts):
        if a == b:
            continue
        surv = np.cumprod(np.where(np.arange(a, b) == a, 1.0, s[a:b]))
        num, den = np.cumsum(x[a:b] * dq[a:b] / surv), np.cumsum(dq[a:b] / surv)
        u[a:b] = np.divide(num, den, out=np.zeros(b - a), where=den > 0)
    return u


def identity(w: Window, src: Source | None = None) -> Parts:
    """Calculation 2: total by the cash identity on the weekly files; parts in closed form."""
    src = src or Source.frozen()
    start, flows = matched_flows(src, w)
    end = {c: float(r["parValue"]) for c, r in src.holdings(w.end).items()}
    qlx = _QL(src, w.start)
    px0 = src.prices(src.price_date(w.start))
    mv0, _ = qlx.value(w.start, start)
    mv1, clean1 = qlx.value(w.end, end)
    ai0 = sum(q * qlx.ratio(c, w.start) * qlx.accrued(c, w.start) / 100 for c, q in start.items())
    ai1 = sum(q * qlx.ratio(c, w.end) * qlx.accrued(c, w.end) / 100 for c, q in end.items())
    coupons = mat_cash = sale_cash = buy_cash = ai_buys = ai_sales = accretion = 0.0
    maturities = sales = cost_end = 0.0
    for c in sorted(set(start) | set(flows)):
        sec, evs, q0 = src.secs[c], flows.get(c, []), start.get(c, 0.0)
        days = [e.day for e in evs]
        signed = np.array([e.par if e.kind in ("auction", "purchase") else -e.par for e in evs])
        # coupons: par held on each coupon date, before that day's other events
        for d in qlx.coupon_days(c, w.start, w.end):
            par_on = q0 + signed[: np.searchsorted(np.array(days, dtype="datetime64[D]"),
                                                   np.datetime64(d), side="left")].sum() if evs else q0
            coupons += par_on * qlx.ratio(c, d) * sec.coupon / 2 / 100
        # par path, and each event's price, ratio and accrued
        q_before = q0 + np.concatenate([[0.0], np.cumsum(signed)[:-1]]) if evs else np.array([])
        r = np.array([qlx.ratio(c, e.day) for e in evs])
        p = np.array([_ql_price(src, e) if e.kind != "maturity" else 100.0 for e in evs])
        ai = np.array([qlx.accrued(c, e.day) if e.kind != "maturity" else 0.0 for e in evs])
        buy = np.array([e.kind in ("auction", "purchase") for e in evs], dtype=bool)
        sell = np.array([e.kind == "sale" for e in evs], dtype=bool)
        mature = np.array([e.kind == "maturity" for e in evs], dtype=bool)
        dq = np.where(mature, q_before, np.abs(signed)) if evs else np.array([])
        buy_cash += float((dq * r * (p + ai) / 100)[buy].sum())
        ai_buys += float((dq * r * ai / 100)[buy].sum())
        sale_cash += float((dq * r * (p + ai) / 100)[sell].sum())
        ai_sales += float((dq * r * ai / 100)[sell].sum())
        paid = dq * (np.maximum(r, 1.0) if sec.kind == "tips" else 1.0)
        mat_cash += float(paid[mature].sum())
        q_end = end.get(c, 0.0)
        if sec.kind == "tips":
            r0, r1 = qlx.ratio(c, w.start), qlx.ratio(c, w.end)
            accretion += (q_end * r1 - q0 * r0 - float((dq * r)[buy].sum()) + float((dq * r)[sell | mature].sum()))
        # weighted-average cost in closed form: purchase 0 is the opening book at the start price
        x0 = qlx.ratio(c, w.start) * (float(px0[c][PRICE_COL]) / 100 - 1) if q0 > 0 else 0.0
        bq = np.concatenate([[q0], dq[buy]]) if evs else np.array([q0])
        bx = np.concatenate([[x0], (r * (p / 100 - 1))[buy]]) if evs else np.array([x0])
        # the share of par surviving the sales between purchases (0: none, so the purchase starts afresh)
        s = np.ones(len(bq))
        k, held, kept = 0, q0, q0
        for i, e in enumerate(evs):
            if buy[i]:
                k += 1
                s[k] = (held / kept) if kept > 0 else 0.0
                held += dq[i]
                kept = held
            elif sell[i] or mature[i]:
                held -= dq[i]
        u = _surviving_average(bq, bx, s) if bq.sum() > 0 else np.zeros(len(bq))
        k = 0
        for i, e in enumerate(evs):
            if buy[i]:
                k += 1
            elif sell[i]:
                sales += dq[i] * (r[i] * (p[i] / 100 - 1) - u[k])
            elif mature[i]:
                maturities += dq[i] * (paid[i] / dq[i] - r[i] - u[k]) if dq[i] > 0 else 0.0
        if q_end > 0:
            cost_end += q_end * (u[k] + qlx.ratio(c, w.end))
    total = mv1 - mv0 + coupons + mat_cash + sale_cash - buy_cash
    interest = coupons + ai1 - ai0 + ai_sales - ai_buys + accretion
    return Parts(mv0, mv1, total, interest, maturities, sales, clean1 - cost_end, end_par=end)


def _ql_price(src: Source, e: Event) -> float:
    if e.quote is None:
        return src.fallback_price(e)
    if e.bill_rate:  # the NY Fed quotes bill operations as a discount rate
        days = (src.secs[e.cusip].maturity - e.day).days
        return float(100 - Fraction(str(e.quote)) * days / 360)
    return e.quote


def yearly_totals(first: int, last: int, calc=replay, src: Source | None = None) -> dict[int, float]:
    """The total result of each calendar year (31 December to 31 December), first..last."""
    return {y: calc(Window(date(y - 1, 12, 31), date(y, 12, 31)), src=src).total_result
            for y in range(first, last + 1)}


# ================================================================== the task

def _gz(text: str | bytes) -> bytes:
    raw = text.encode() if isinstance(text, str) else text
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9, mtime=0) as f:
        f.write(raw)
    return buf.getvalue()


def task_files(src: Source, w: Window) -> list[DataFile]:
    """The window's cut of each raw file: rows unchanged, FRN rows and operations left out."""
    weeks = [d for d in src.dates() if w.start <= d <= w.end]
    lines = []
    for d in weeks:
        reply = src.weekly[d]
        lines.append(json.dumps({**reply, "soma": {**reply["soma"], "holdings": keep_treasuries(
            reply["soma"]["holdings"])}}, separators=(",", ":")))
    ops = [o for o in src.ops if "FRN" not in o["operationType"] and "Agency" not in o["operationType"]
           and w.start < date.fromisoformat(o["settlementDate"]) <= w.end]
    ops.sort(key=lambda o: (o["operationDate"], o["operationId"]))
    cusips = {c for d in weeks for c in src.holdings(d)} | {x["cusip"] for o in ops for x in o["details"]}
    rows = [r for r in src.auction_rows if r["floating_rate"] != "Yes" and r["auction_date"] <= iso(w.end)
            and (r["cusip"] in cusips or (w.start < date.fromisoformat(r["issue_date"]) <= w.end
                                          and _num(r["soma_accepted"]) > 0))]
    rows.sort(key=lambda r: (r["auction_date"], r["cusip"]))
    published = [r for r in src.bls if r["period"].startswith("M") and r["period"] != "M13" and
                 date(int(r["year"]) + int(r["period"][1:]) // 12, int(r["period"][1:]) % 12 + 1, 15) <= w.end]
    published.sort(key=lambda r: (r["year"], r["period"]), reverse=True)
    cpi = {"status": "REQUEST_SUCCEEDED", "message": [],
           "Results": {"series": [{"seriesID": "CUUR0000SA0", "data": published}]}}
    d0, d1 = src.price_date(w.start), src.price_date(w.end)
    extra = [DataFile(f_prices(d), src.fedinvest[d],
                      f"TreasuryDirect FedInvest security prices for {iso(d)}, the date of an operation the NY Fed "
                      "published without a price (as above)") for d in src.unpriced(w.start, w.end)
             if d in src.fedinvest and d not in (d0, d1)]
    return [
        DataFile(F_HOLDINGS, _gz("\n".join(lines) + "\n"),
                 f"NY Fed SOMA Treasury holdings for every weekly as-of date from {iso(w.start)} to {iso(w.end)}: one "
                 "reply of the NY Fed Markets API's SOMA Treasury holdings by as-of date per line, as served, with "
                 "the FRN rows taken out (gzip)"),
        DataFile(F_OPS, _gz(json.dumps({"treasury": {"auctions": ops}}, indent=1)),
                 "NY Fed Markets API Treasury outright operation results (purchases and sales, with each "
                 f"security's accepted par and prices) settling after {iso(w.start)} and on or before {iso(w.end)}, "
                 "as served, FRN and agency debt operations taken out (gzip)"),
        DataFile(F_AUCTIONS, _gz(json.dumps({"data": rows}, indent=1)),
                 "FiscalData Treasury auctions (auctions_query) rows, unchanged: every auction to "
                 f"{iso(w.end)} of each security in the holdings or operations files, and every auction issued in "
                 "the window with SOMA add-ons (FRNs taken out) (gzip)"),
        DataFile(f_prices(d0), src.fedinvest[d0],
                 f"TreasuryDirect FedInvest security prices for {iso(d0)} (securityprice.csv as downloaded; no "
                 "header: CUSIP, security type, rate, maturity date, call date, buy, sell, end of day)"),
        DataFile(f_prices(d1), src.fedinvest[d1],
                 f"TreasuryDirect FedInvest security prices for {iso(d1)} (as above)"),
        DataFile(F_CPI, json.dumps(cpi, indent=1) + "\n",
                 "BLS Public Data API CPI-U, U.S. city average, all items, not seasonally adjusted (series "
                 f"CUUR0000SA0): every month from 2009 that BLS had published by {iso(w.end)}, newest first"),
        *extra,
    ]


def outputs() -> list[Output]:
    return [
        Output("market_value_start", "USD", TOL, "market value of the book on the start date"),
        Output("market_value_end", "USD", TOL, "market value of the book on the end date"),
        Output("total_result", "USD", TOL, "profit (positive) or loss over the window"),
        Output("interest", "USD", TOL, "interest, as defined"),
        Output("maturities", "USD", TOL, "result on maturities, as defined"),
        Output("sales", "USD", TOL, "result on sales, as defined"),
        Output("change_in_market_value", "USD", TOL, "end market value excluding accrued interest less end cost"),
    ]


def question(w: Window) -> str:
    a, b = iso(w.start), iso(w.end)
    return (
        "You cover the Federal Reserve's System Open Market Account (SOMA). Work out the profit and loss of its "
        f"Treasury bills, notes and bonds and TIPS from {a} to {b}, from the raw files only. Floating rate notes "
        "and mortgage-backed securities are left out: the files hold no FRN rows, operations or auctions. "
        f"The book on {a} is the holdings file's rows for that date. After that it changes only through NY Fed "
        "outright purchases and sales (on their settlement dates), SOMA's add-ons at Treasury auctions (the "
        "auction record's SOMA accepted amount, on the issue date) and maturities; the weekly holdings rows let "
        "you check the book (a row that differs from the events by less than 1,000 dollars of par is rounding in "
        "the feed: follow the events). "
        "Value a holding at FedInvest's end of day price for the date, a clean price per 100 (a TIPS's real price), "
        "plus accrued interest, both on inflation-adjusted principal for a TIPS: its par times Treasury's index "
        "ratio for the date (with Treasury's rule for a CPI month BLS never published). Coupons are semiannual on "
        "the schedule back from maturity, paid on their scheduled dates, and accrue by actual days in the coupon "
        "period; a TIPS's coupon is paid on its inflation-adjusted principal and its principal at maturity is the "
        "larger of that and par. "
        "Report market_value_start and market_value_end, the book's market value on each date, and total_result: "
        "the change in market value plus everything the book received (coupons, principal repaid at maturity, "
        "sale proceeds with their accrued interest) less everything it paid (purchases and auction add-ons, with "
        "their accrued interest). Split the total into four parts that add up to it. interest: the coupons "
        "received, plus accrued interest held at the end less that held at the start, plus accrued interest "
        "received in sales less accrued interest paid in purchases, plus TIPS inflation accretion (par times the "
        "rise in the index ratio while held). maturities: the principal repaid at maturity less the cost of the "
        "holdings that matured. sales: the sale proceeds without accrued interest less the cost of the holdings "
        "sold. change_in_market_value: the book's market value without accrued interest at the end less its cost "
        "at the end. "
        "Keep a weighted-average cost per CUSIP, without accrued interest (accrued interest paid belongs to "
        "interest). The price each holding costs, in this order: the NY Fed operation's weighted average accepted "
        "price for a purchase or sale (a bill operation quotes a discount rate: its price is the one that rate "
        "gives on the settlement date; where the results show no price, FedInvest's end of day price on the "
        "operation date); the auction price for an add-on (a TIPS's unadjusted price); and for the book "
        f"already held on {a}, FedInvest's end of day price on that date. A TIPS's cost is on inflation-adjusted "
        "principal: its real price times the index ratio on the date it is bought, rising by par times the rise "
        "in the index ratio while held (the same accretion as in interest). A sale or a maturity takes out the "
        "CUSIP's average cost at the time. Events on the same date go in this order: coupons, maturities, auction "
        "add-ons, purchases, sales.")


def _variant(parts: Parts) -> dict[str, float]:
    out = parts.answers()
    out["total_result"] = parts.parts_sum()
    return out


VARIANTS = {
    "bill-discount-as-price": Conv(bill_discount_as_price=True),
    "missed-inflation-accretion": Conv(inflation_accretion=False),
    "missed-coupons-or-maturities": Conv(coupons_and_maturities=False),
    "par-as-cost": Conv(par_as_cost=True),
}


def build_window(w: Window, iid: str, limits: dict | None = None, src: Source | None = None) -> Instance:
    """One task for window `w`. Raises Disagreement unless both calculations agree on every output within a
    tenth of its tolerance and, in each, the four parts add up to the total."""
    src = src or Source.frozen()
    if w.start not in window_dates(src) or w.end not in window_dates(src) or w.end <= w.start:
        raise Redraw(f"{w}: both ends must be SOMA as-of dates with FedInvest prices")
    one, two = replay(w, src=src), identity(w, src)
    for name, p in (("replay", one), ("identity", two)):
        if abs(p.parts_sum() - p.total_result) > TOL.allowance(p.total_result) / 10:
            raise Disagreement(f"{iid} {name}: parts {p.parts_sum()} vs total {p.total_result}")
    outs = outputs()
    answers = one.answers()
    variants = keep_distinct(outs, answers, {k: _variant(replay(w, conv, src)) for k, conv in VARIANTS.items()})
    files = task_files(src, w)
    d0, d1 = src.price_date(w.start), src.price_date(w.end)
    weeks = len([d for d in src.dates() if w.start <= d <= w.end])
    return Instance(
        iid, AREA, 4, NAME,
        instrument={"portfolio": "Federal Reserve SOMA: Treasury bills, notes and bonds and TIPS (FRNs and "
                                 "mortgage-backed securities left out)",
                    "holdings_file": F_HOLDINGS, "weekly_files": weeks, "operations_file": F_OPS,
                    "auctions_file": F_AUCTIONS},
        market={"start_date": iso(w.start), "end_date": iso(w.end), "price_files": [f_prices(d0), f_prices(d1)],
                "price_column": "end of day", "cpi_file": F_CPI},
        question=question(w), outputs=outs, answers=answers, check=two.answers(), variants=variants,
        sources=[("answers: event replay from the raw files (weighted-average cost per CUSIP and a cash ledger; "
                 "market values by soma_analyst.own_line: act/act ICMA accrual, Treasury index ratios)"),
                 ("check: cash identity on the weekly holdings files (each week's par change matched to the events), "
                 "QuantLib coupon schedules and accrued interest, exact-fraction index ratios, closed-form "
                 "weighted-average cost")],
        tracks=["analyst"], files=files, limits=limits)


def limits_for(w: Window) -> dict:
    return dict(LIMITS_LONG if (w.end - w.start).days > LONG_DAYS else LIMITS_SHORT)


def practice_instances() -> list[Instance]:
    """One task per published practice window (data/fed_pnl/practice_windows.json)."""
    return [build_window(w, w.id, limits_for(w)) for w in practice_windows()]


def build(rng: random.Random, iid: str) -> Instance:
    """A scored draw: a window of 3 to 30 months between two window dates, never a practice window."""
    ds = window_dates()
    i = rng.randrange(len(ds) - 4)
    j = min(len(ds) - 1, i + rng.randint(3, 30))
    w = Window(ds[i], ds[j])
    if is_practice(w):
        raise Redraw(f"{w}: a published practice window")
    return build_window(w, iid, limits_for(w))


register(Template(NAME, AREA, 4, retrying(build),
                  "Fed SOMA Treasury P&L over a window: market values, total, interest, maturities, sales "
                  "and change in market value from the NY Fed, FiscalData, FedInvest and BLS files"))
