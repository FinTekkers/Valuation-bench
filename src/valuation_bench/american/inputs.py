"""Shared inputs for both American engines: units, tolerances, day count, the zero curve and
the dividend rule. numpy only: this module and `engine_crr` never import QuantLib.

Every unit, bump size and tolerance the book uses is defined here once.

`templates.rates_fx.bootstrap` is a numpy bootstrap too, but it is not reused: `rates_fx`
imports QuantLib at module load, which the CRR engine (and so this module) must never do.
"""
from __future__ import annotations

import calendar
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import numpy as np

from valuation_bench.core import Tolerance

# --- conventions --------------------------------------------------------------------------

DAY_COUNT = "Actual/365 Fixed"  # expiry, every dividend ex-date and every curve pillar
DIVIDEND_RULE = ("a cash dividend is in an option's life when valuation date < ex-date <= expiry; "
                 "escrowed: the tree or grid runs on spot minus the PV of those dividends, and an "
                 "exercise at time t, expiry included, adds back the PV of those with ex-date "
                 "time >= t (an ex-date is cum-dividend at that instant)")
DV01_DEFINITION = ("change in position value, USD, for a parallel +0.01% shift of every "
                   "continuously compounded zero rate, implied vol held: RHO / 100 x multiplier "
                   "x contracts; positive when the position gains as rates rise")


def year_frac(d0: date, d1: date) -> float:
    """Actual/365 Fixed year fraction."""
    return (d1 - d0).days / 365.0


# --- units and bumps ----------------------------------------------------------------------

VOL_POINT = 0.01  # vega is quoted per 1 vol point (0.01 of vol)
VEGA_H = 0.005  # central vol bump (half a vol point each way) used to estimate vega
DV01_SHIFT = 0.0001  # +0.01% parallel shift of every zero rate
DOLLAR_GAMMA_MOVE = 0.01  # dollar gamma: change in dollar delta for a 1% spot move
IV_BRACKET = (0.01, 3.0)  # implied vol search range, decimal
IV_XTOL = 1e-10
IV_GUESS_STEP = 0.002  # first bracket step around a coarse-grid guess

UNITS: dict[str, str] = {
    "implied_vol": "decimal (0.25 = 25%)",
    "delta": "shares per option share",
    "gamma": "delta per $1 of spot, per option share",
    "vega": "USD per position per 1 vol point",
    "dv01": "USD per position per +0.01% parallel zero-rate shift",
    "dollar_delta": "USD per position: delta x spot x multiplier x contracts (+ shares x spot)",
    "dollar_gamma": "USD per position: gamma x spot^2 x 0.01 x multiplier x contracts",
}

# --- task tolerances (owner ruling, 25 Dec); the two engines must agree within a tenth ------
# Set once, before any agreement test; anchors.ANCHOR_SHA256 fingerprints them. Never edit
# them to make a test pass. A floor only matters near zero.
TOLERANCES: dict[str, Tolerance] = {  # per position
    "implied_vol": Tolerance("absolute", 0.001),
    "delta": Tolerance("absolute", 0.005),
    "gamma": Tolerance("relative", 0.02, floor=1e-6),
    "vega": Tolerance("relative", 0.01, floor=0.1),
    "dv01": Tolerance("relative", 0.02, floor=0.1),
    "dollar_delta": Tolerance("relative", 0.01, floor=1.0),
    "dollar_gamma": Tolerance("relative", 0.01, floor=1.0),
}
TOTAL_TOLERANCES: dict[str, Tolerance] = {  # per stock and for the book
    k: Tolerance("relative", 0.01, floor=1.0) for k in ("dollar_delta", "dollar_gamma", "vega", "dv01")
}
AGREEMENT_FRACTION = 10  # engines agree within tolerance / 10, as core.agree


# --- data ---------------------------------------------------------------------------------

@dataclass(frozen=True)
class ParYield:
    tenor: str  # as Treasury labels it: "1 Mo", "1.5 Month", "2 Yr"
    pillar: date
    yield_pct: float


@dataclass(frozen=True)
class Dividend:
    ex_date: date
    amount: float  # USD per share


@dataclass(frozen=True)
class OptionSpec:
    right: str  # "call" | "put"
    strike: float
    expiry: date

    def __post_init__(self):
        if self.right not in ("call", "put"):
            raise ValueError(f"option right must be call or put, got {self.right!r}")


@dataclass(frozen=True)
class Position:
    id: str
    ticker: str
    option: OptionSpec
    multiplier: float  # shares per contract
    contracts: float  # signed: negative = written
    market_price: float  # per option share, USD


@dataclass(frozen=True)
class Stock:
    ticker: str
    spot: float
    shares: float  # held by the book's own fund; 0 when the price comes from another fund


@dataclass(frozen=True)
class Greeks:
    """One option share: price, delta and gamma per share; vega per vol point; dv01 per +1bp."""

    price: float
    delta: float
    gamma: float
    vega: float
    dv01: float


@dataclass(frozen=True)
class ZeroCurve:
    """Continuously compounded zero rates at Actual/365 Fixed times from `val`, linear in zero
    rate against time, flat at both ends. dates[0] is `val` (the t=0 node)."""

    val: date
    dates: tuple[date, ...]
    rates: tuple[float, ...]

    def __post_init__(self):
        if len(self.dates) != len(self.rates) or not self.dates or self.dates[0] != self.val:
            raise ValueError("ZeroCurve: dates must start at val and match rates")
        if any(b <= a for a, b in zip(self.dates, self.dates[1:])):
            raise ValueError("ZeroCurve: dates must be increasing")

    @property
    def times(self) -> np.ndarray:
        return np.array([year_frac(self.val, d) for d in self.dates])

    def zero(self, t):
        return np.interp(t, self.times, np.array(self.rates))

    def df(self, t):
        t = np.asarray(t, dtype=float)
        return np.exp(-self.zero(t) * t)

    def shifted(self, dz: float) -> ZeroCurve:
        return ZeroCurve(self.val, self.dates, tuple(r + dz for r in self.rates))

    @classmethod
    def flat(cls, val: date, rate: float, end: date) -> ZeroCurve:
        return cls(val, (val, end), (rate, rate))


# --- root finder (the package has no scipy) -----------------------------------------------

def brent(f: Callable[[float], float], lo: float, hi: float, xtol: float = 1e-14,
          maxiter: int = 200) -> float:
    """A root of f in [lo, hi] by Brent's method; f(lo) and f(hi) must differ in sign."""
    a, b = lo, hi
    fa, fb = f(a), f(b)
    if fa == 0:
        return a
    if fb == 0:
        return b
    if fa * fb > 0:
        raise ValueError(f"brent: no sign change on [{lo}, {hi}] (f={fa}, {fb})")
    c, fc = a, fa
    d = e = b - a
    for _ in range(maxiter):
        if fb * fc > 0:
            c, fc = a, fa
            d = e = b - a
        if abs(fc) < abs(fb):
            a, b, c = b, c, b
            fa, fb, fc = fb, fc, fb
        tol = 2 * np.finfo(float).eps * abs(b) + xtol / 2
        m = (c - b) / 2
        if abs(m) <= tol or fb == 0:
            return b
        if abs(e) >= tol and abs(fa) > abs(fb):
            s = fb / fa
            if a == c:  # secant
                p, q = 2 * m * s, 1 - s
            else:  # inverse quadratic
                qq, r = fa / fc, fb / fc
                p = s * (2 * m * qq * (qq - r) - (b - a) * (r - 1))
                q = (qq - 1) * (r - 1) * (s - 1)
            if p > 0:
                q = -q
            p = abs(p)
            if 2 * p < min(3 * m * q - abs(tol * q), abs(e * q)):
                e, d = d, p / q
            else:
                d = e = m
        else:
            d = e = m
        a, fa = b, fb
        b += d if abs(d) > tol else math.copysign(tol, m)
        fb = f(b)
    raise ValueError(f"brent: no convergence in {maxiter} iterations on [{lo}, {hi}]")


# --- the zero curve from Treasury par yields ----------------------------------------------

def add_months(d: date, n: int) -> date:
    """d plus n calendar months, clamped to the month's last day; no business-day roll."""
    y, m = divmod(d.month - 1 + n, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


_TENOR = re.compile(r"^(\d+(?:\.\d+)?) (Mo|Month|Months|Yr|Year|Years)$")


def tenor_months(tenor: str) -> float:
    m = _TENOR.match(tenor.strip())
    if not m:
        raise ValueError(f"unknown Treasury tenor {tenor!r}")
    n = float(m.group(1))
    return n * 12 if m.group(2).startswith("Y") else n


def pillar_date(val: date, tenor: str) -> date:
    """`val` plus the tenor. Whole months add calendar months; Treasury's 1.5 month point is
    its 6-week bill, so it is `val` + 42 days."""
    months = tenor_months(tenor)
    if months == 1.5:
        return date.fromordinal(val.toordinal() + 42)
    if months != int(months):
        raise ValueError(f"unsupported Treasury tenor {tenor!r}")
    return add_months(val, int(months))


def par_flows(val: date, p: ParYield) -> list[tuple[date, float]]:
    """Cash flows per 1 face of the par instrument behind one par yield.

    Up to 6 months: one flow of 1 + y * T. Longer: a semiannual bond, coupon y/2, dates rolled
    back from the pillar; a short first period accrues y/2 x its days / the full period's days.
    """
    y = p.yield_pct / 100
    if tenor_months(p.tenor) <= 6:
        return [(p.pillar, 1 + y * year_frac(val, p.pillar))]
    dates = []
    k = 0
    while (c := add_months(p.pillar, -6 * k)) > val:
        dates.append(c)
        k += 1
    dates.reverse()
    flows = [(c, y / 2) for c in dates]
    first, prev = dates[0], add_months(p.pillar, -6 * len(dates))  # from the pillar, not dates[0]
    if prev < val:
        flows[0] = (first, y / 2 * (first - val).days / (first - prev).days)
    flows[-1] = (flows[-1][0], flows[-1][1] + 1)
    return flows


def par_bond_price(curve: ZeroCurve, val: date, p: ParYield) -> float:
    flows = par_flows(val, p)
    t = np.array([year_frac(val, d) for d, _ in flows])
    return float(np.dot([a for _, a in flows], curve.df(t)))


def bootstrap_par(val: date, par: list[ParYield]) -> ZeroCurve:
    """Zero curve that reprices every par yield to par, one pillar at a time by `brent`.
    The t=0 node carries the first pillar's zero rate (flat short end)."""
    par = sorted(par, key=lambda p: p.pillar)
    if not par or par[0].pillar <= val:
        raise ValueError("bootstrap_par: need par yields with pillars after the valuation date")
    if len({p.pillar for p in par}) != len(par):
        raise ValueError("bootstrap_par: two par yields share a pillar date")
    dates: list[date] = [val]
    rates: list[float] = [0.0]
    for i, p in enumerate(par):
        def err(z: float, p=p, i=i) -> float:
            rs = ([z] if i == 0 else rates) + [z]
            return par_bond_price(ZeroCurve(val, tuple(dates + [p.pillar]), tuple(rs)), val, p) - 1
        z = brent(err, -0.5, 1.0)
        if i == 0:
            rates[0] = z
        dates.append(p.pillar)
        rates.append(z)
    return ZeroCurve(val, tuple(dates), tuple(rates))


# --- dividends ----------------------------------------------------------------------------

def dividends_in_life(val: date, expiry: date, divs: list[Dividend]) -> list[Dividend]:
    """The dividends an option's escrow holds: val < ex_date <= expiry (see DIVIDEND_RULE).
    An ex-date on the valuation date is already in the spot; one after expiry never matters."""
    return sorted((d for d in divs if val < d.ex_date <= expiry), key=lambda d: d.ex_date)


# --- books --------------------------------------------------------------------------------

@dataclass(frozen=True)
class Book:
    book_id: str
    fund: str
    valuation_date: date
    par_yields: tuple[ParYield, ...]
    curve: ZeroCurve
    stocks: dict[str, Stock]
    dividends: dict[str, tuple[Dividend, ...]]  # by ticker
    positions: tuple[Position, ...]

    def option_dividends(self, pos: Position) -> list[Dividend]:
        return dividends_in_life(self.valuation_date, pos.option.expiry,
                                 list(self.dividends.get(pos.ticker, ())))


def _num(row: dict, key: str, where: str) -> float:
    if key not in row:
        raise ValueError(f"{where}: missing {key!r}")
    try:
        x = float(row[key])
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{where}: {key}={row[key]!r} is not a number") from exc
    if not math.isfinite(x):
        raise ValueError(f"{where}: {key}={row[key]!r} is not finite")
    return x


def _date(row: dict, key: str, where: str) -> date:
    try:
        return date.fromisoformat(row[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{where}: {key!r} is not an ISO date") from exc


def load_book(path: Path) -> Book:
    """A practice book from a frozen market-data extract (`data/market/*.json`, VB-17).

    Reads option, stock, par-yield rate and dividend rows; Treasury holdings are not part of
    an American option book and are ignored. The valuation date is `priced_on`. A stock's
    shares count only when the book's own fund holds them (`held_by`).
    """
    path = Path(path)
    data = json.loads(path.read_text())
    where = path.name
    for k in ("fund", "priced_on", "rows"):
        if k not in data:
            raise ValueError(f"{where}: missing {k!r}")
    fund = data["fund"]["name"]
    val = _date(data, "priced_on", where)
    par, stocks, divs, options = [], {}, {}, []
    for i, row in enumerate(data["rows"]):
        w = f"{where} row {i}"
        kind = row.get("kind")
        if kind == "rate":
            if row.get("curve") != "par_yield" or _date(row, "date", w) != val:
                raise ValueError(f"{w}: rate rows must be par yields dated {val}")
            par.append(ParYield(row["tenor"], pillar_date(val, row["tenor"]),
                                _num(row, "par_yield_pct", w)))
        elif kind == "stock":
            t = row["ticker"]
            if t in stocks:
                raise ValueError(f"{w}: two stock rows for {t}")
            spot = _num(row, "price", w)
            if spot <= 0:
                raise ValueError(f"{w}: stock price must be positive")
            shares = _num(row, "shares", w) if row.get("held_by") == fund else 0.0
            stocks[t] = Stock(t, spot, shares)
        elif kind == "dividend":
            amount = _num(row, "amount_per_share", w)
            if amount < 0:
                raise ValueError(f"{w}: negative dividend")
            divs.setdefault(row["ticker"], []).append(Dividend(_date(row, "ex_date", w), amount))
        elif kind == "option":
            options.append((w, row))
        elif kind != "treasury":
            raise ValueError(f"{w}: unknown row kind {kind!r}")
    if not par:
        raise ValueError(f"{where}: no par-yield rows")
    curve = bootstrap_par(val, par)
    last_pillar = curve.dates[-1]
    positions, ids = [], set()
    for w, row in options:
        if row.get("exercise_style") != "American":
            raise ValueError(f"{w}: only American options are valued")
        t = row["ticker"]
        if t not in stocks:
            raise ValueError(f"{w}: no stock row gives a spot for {t}")
        opt = OptionSpec(row["right"], _num(row, "strike", w), _date(row, "expiry", w))
        if opt.strike <= 0:
            raise ValueError(f"{w}: strike must be positive")
        if not val < opt.expiry <= last_pillar:
            raise ValueError(f"{w}: expiry {opt.expiry} must be after {val} and on or before the "
                             f"last curve pillar {last_pillar}")
        contracts, mult = _num(row, "contracts", w), _num(row, "shares_per_contract", w)
        if contracts == 0 or mult <= 0:
            raise ValueError(f"{w}: contracts must be non-zero and the multiplier positive")
        market = _num(row, "value_usd", w) / (contracts * mult)
        if market <= 0:
            raise ValueError(f"{w}: value_usd gives a non-positive option price {market}")
        pid = row.get("id") or f"{t} {opt.expiry} {opt.right[0].upper()}{opt.strike:g}"
        if pid in ids:
            raise ValueError(f"{w}: duplicate position {pid}")
        ids.add(pid)
        positions.append(Position(pid, t, opt, mult, contracts, market))
    return Book(path.stem, fund, val, tuple(par), curve, stocks,
                {t: tuple(v) for t, v in divs.items()}, tuple(positions))
