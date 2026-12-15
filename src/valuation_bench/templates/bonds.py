"""Bond templates: accrued, price/yield, risk, T-bills, TIPS, Treasury FRNs, callables, 32nds.

Ground truth: the FinTekkers valuation-service (``valuation_bench.fintekkers``)
for every output it computes; our own street-convention formulas and QuantLib
(or an independent algorithm) for the rest. Each template's ``sources`` names
which method produced ``answers`` and which produced ``check``.

Conventions stated vs implicit:

- ``bonds.accrued-interest`` (1), ``bonds.tbill-yields`` (1),
  ``bonds.price-from-yield`` (2), ``bonds.yield-and-risk`` (2): every
  convention is stated in the instrument.
- ``bonds.tips-inflation`` (3): the reference-CPI rule (3-month lag, daily
  interpolation between CPI(m-3) and CPI(m-2)) is left implicit ("US Treasury
  TIPS"); the Appendix B rounding is stated.
- ``bonds.frn-lockout`` (3): the index conversion, effective date and lockout
  are stated; the holiday calendar is given as an explicit list.
- ``bonds.callable-ytw`` (3): day count (30/360 US), semiannual compounding
  and the street yield convention are implicit ("US corporate bond").
- ``bonds.treasury-32nds`` (4): the price is a dealer-run quote in 32nds; T+1
  settlement and act/act ICMA are implicit ("US Treasury note"); holidays are
  an explicit list.

US bonds have no ex-coupon period, so no template uses one. Coupon dates are
unadjusted. Fixed-rate tasks always leave at least two coupon periods to the
redemption date, so the street convention never falls back to simple interest
in a final period.
"""
from __future__ import annotations

import calendar
import math
import random
import re
from datetime import date, timedelta
from fractions import Fraction

import numpy as np
import QuantLib as ql

from .. import fintekkers as fk
from ..core import Instance, Output, Template, Tolerance, register

AREA = "bonds"
VS = fk.SERVICE
FACE_1MM = 1_000_000
# valuation-service calendars (US_SIFMA) end 2028-12-31, so settlements stay inside it
LAST_SETTLE = date(2028, 12, 15)



class Redraw(Exception):
    """This draw is unusable (degenerate dates, unrealistic yields): draw again from the same rng."""


def retrying(build, tries: int = 200):
    def wrapped(rng: random.Random, iid: str) -> Instance:
        for _ in range(tries):
            try:
                return build(rng, iid)
            except Redraw:
                continue
        raise RuntimeError(f"{build.__name__}: no usable draw in {tries} tries")
    wrapped.__name__ = build.__name__
    return wrapped


# ------------------------------------------------------------------ dates and day counts


def is_eom(d: date) -> bool:
    return d.day == calendar.monthrange(d.year, d.month)[1]


def add_months(d: date, n: int, eom: bool = False) -> date:
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    last = calendar.monthrange(y, m)[1]
    return date(y, m, last if eom else min(d.day, last))


def coupon_dates(maturity: date, freq: int, start: date) -> list[date]:
    """Unadjusted coupon dates from the last one on or before `start` to maturity."""
    step = 12 // freq
    eom = is_eom(maturity)
    out, k = [], 0
    while True:
        d = add_months(maturity, -step * k, eom)
        out.append(d)
        if d <= start:
            break
        k += 1
    return out[::-1]


def days_30_360_us(d1: date, d2: date) -> int:
    """30/360 US (bond basis). The templates never put d1 on the last day of February."""
    a, b = d1.day, d2.day
    if a == 31:
        a = 30
    if b == 31 and a >= 30:
        b = 30
    return 360 * (d2.year - d1.year) + 30 * (d2.month - d1.month) + (b - a)


def accrual(dc: str, prev: date, nxt: date, settle: date, freq: int) -> tuple[int, float]:
    """(days accrued, fraction of the coupon period accrued)."""
    if dc == "act/act-icma":
        return (settle - prev).days, (settle - prev).days / (nxt - prev).days
    if dc == "30/360-us":
        n = days_30_360_us(prev, settle)
        return n, n / (360 / freq)
    if dc == "act/360":
        n = (settle - prev).days
        return n, n * freq / 360
    if dc == "act/365":
        n = (settle - prev).days
        return n, n * freq / 365
    raise ValueError(dc)


def us_holidays(year: int) -> list[date]:
    """US federal (Fedwire / Treasury settlement) holidays, with weekend observance."""
    def nth(month, weekday, n):
        d = date(year, month, 1)
        d += timedelta((weekday - d.weekday()) % 7)
        return d + timedelta(7 * (n - 1))

    def last(month, weekday):
        d = date(year, month, calendar.monthrange(year, month)[1])
        return d - timedelta((d.weekday() - weekday) % 7)

    def observed(d):
        return d + timedelta(1) if d.weekday() == 6 else d - timedelta(1) if d.weekday() == 5 else d

    days = [observed(date(year, 1, 1)), nth(1, 0, 3), nth(2, 0, 3), last(5, 0),
            observed(date(year, 6, 19)), observed(date(year, 7, 4)), nth(9, 0, 1), nth(10, 0, 2),
            observed(date(year, 11, 11)), nth(11, 3, 4), observed(date(year, 12, 25))]
    return sorted(d for d in days if d.year == year)


def holiday_list(start: date, end: date) -> list[date]:
    return [h for y in range(start.year, end.year + 1) for h in us_holidays(y) if start <= h <= end]


def is_business(d: date, holidays) -> bool:
    return d.weekday() < 5 and d not in holidays


def add_business_days(d: date, n: int, holidays) -> date:
    step = 1 if n >= 0 else -1
    while n:
        d += timedelta(step)
        if is_business(d, holidays):
            n -= step
    return d


def np_busday(d: date, n: int, holidays, roll="forward") -> date:
    """numpy's business-day offset: the independent check for add_business_days."""
    hol = np.array([str(h) for h in holidays], dtype="datetime64[D]")
    out = np.busday_offset(np.datetime64(str(d)), n, roll=roll, holidays=hol)
    return date.fromisoformat(str(out))


def iso(d: date) -> str:
    return d.isoformat()


def rand_date(rng: random.Random, start: date, end: date) -> date:
    return start + timedelta(rng.randrange((end - start).days + 1))


def business_date(rng: random.Random, start: date, end: date, holidays=()) -> date:
    d = rand_date(rng, start, end)
    while not is_business(d, holidays):
        d += timedelta(1)
    return d


# ------------------------------------------------------------------ street-convention bond math

class Bond:
    """A fixed-coupon bullet (or truncated-at-call) bond seen from one settlement date."""

    def __init__(self, coupon_pct: float, maturity: date, settle: date, dc: str, freq: int = 2,
                 redemption: float = 100.0):
        self.c, self.mat, self.settle, self.dc, self.f = coupon_pct, maturity, settle, dc, freq
        self.red = redemption
        cds = coupon_dates(maturity, freq, settle)
        self.prev, self.next = cds[0], cds[1]
        self.flows = cds[1:]
        self.n = len(self.flows)
        self.days, self.frac = accrual(dc, self.prev, self.next, settle, freq)
        self.accrued = coupon_pct / freq * self.frac
        if dc == "act/act-icma":
            self.w = (self.next - settle).days / (self.next - self.prev).days
        else:
            self.w = 1 - self.frac

    def cash(self, k: int) -> float:
        return self.c / self.f + (self.red if k == self.n - 1 else 0.0)

    def dirty(self, y: float, comp: int | None = None) -> float:
        """Dirty price per 100 at yield y (decimal); `comp` overrides the compounding frequency."""
        g = comp or self.f
        return sum(self.cash(k) / (1 + y / g) ** ((k + self.w) * g / self.f) for k in range(self.n))

    def risk(self, y: float, comp: int | None = None) -> dict:
        g = comp or self.f
        p = mac = cx = 0.0
        for k in range(self.n):
            t = (k + self.w) / self.f  # years
            pv = self.cash(k) / (1 + y / g) ** (t * g)
            p += pv
            mac += t * pv
            cx += pv * t * (t + 1 / g) / (1 + y / g) ** 2
        mac /= p
        mod = mac / (1 + y / g)
        return {"dirty": p, "macaulay": mac, "modified": mod, "convexity": cx / p,
                "dv01": mod * p / 100 * FACE_1MM * 1e-4}

    def yield_from_clean(self, clean: float, comp: int | None = None, dirty_given=False) -> float:
        """Newton's method on the street price equation."""
        target = clean if dirty_given else clean + self.accrued
        y = self.c / 100 or 0.04
        for _ in range(100):
            g = comp or self.f
            p = self.dirty(y, comp)
            dp = -sum((k + self.w) / self.f * self.cash(k) / (1 + y / g) ** ((k + self.w) * g / self.f + 1)
                      for k in range(self.n))
            step = (p - target) / dp
            y -= step
            if abs(step) < 1e-14:
                return y
        raise Redraw("yield did not converge")


# ------------------------------------------------------------------ QuantLib second method

def qd(d: date) -> ql.Date:
    return ql.Date(d.day, d.month, d.year)


QL_DC = {"act/act-icma": lambda: ql.ActualActual(ql.ActualActual.ISMA),
         "30/360-us": lambda: ql.Thirty360(ql.Thirty360.USA)}
QL_FREQ = {1: ql.Annual, 2: ql.Semiannual, 4: ql.Quarterly}


def ql_bond(coupon_pct: float, maturity: date, settle: date, dc: str, freq=2, redemption=100.0):
    first = coupon_dates(maturity, freq, settle)[0]
    sch = ql.Schedule(qd(first), qd(maturity), ql.Period(QL_FREQ[freq]), ql.NullCalendar(),
                      ql.Unadjusted, ql.Unadjusted, ql.DateGeneration.Backward, is_eom(maturity))
    b = ql.FixedRateBond(0, 100.0, sch, [coupon_pct / 100], QL_DC[dc](), ql.Unadjusted, redemption)
    return b


def ql_yield(b, clean: float, settle: date, dc: str, freq=2) -> float:
    return ql.BondFunctions.bondYield(b, ql.BondPrice(clean, ql.BondPrice.Clean), QL_DC[dc](),
                                      ql.Compounded, QL_FREQ[freq], qd(settle), 1e-13, 500, 0.05)


def ql_risk(b, y: float, settle: date, dc: str, freq=2) -> dict:
    s = qd(settle)
    ir = ql.InterestRate(y, QL_DC[dc](), ql.Compounded, QL_FREQ[freq])
    dirty = ql.BondFunctions.cleanPrice(b, ir, s) + b.accruedAmount(s)

    def bumped(h):
        return ql.BondFunctions.cleanPrice(
            b, ql.InterestRate(y + h, QL_DC[dc](), ql.Compounded, QL_FREQ[freq]), s) + b.accruedAmount(s)
    return {"dirty": dirty,
            "macaulay": ql.BondFunctions.duration(b, ir, ql.Duration.Macaulay, s),
            "modified": ql.BondFunctions.duration(b, ir, ql.Duration.Modified, s),
            "convexity": ql.BondFunctions.convexity(b, ir, s),
            # central 1bp bump, $ per 1mm face
            "dv01": (bumped(-1e-4) - bumped(1e-4)) / 2 / 100 * FACE_1MM}


# ------------------------------------------------------------------ valuation-service requests

VS_DC = {"act/act-icma": "ACT_ACT_ICMA", "30/360-us": "THIRTY_360_US"}


def vs_fixed(product: str, coupon_pct: float, issue: date, maturity: date, settle: date, dc: str,
             clean: float, face: float, measures: list[str], calls=None) -> dict:
    req = {"product_type": product, "coupon": coupon_pct, "frequency": 2, "day_count": VS_DC[dc],
               "issue_date": iso(issue), "maturity_date": iso(maturity), "settlement": iso(settle),
               "clean_price": round(clean, 10), "face": face, "measures": measures}
    if calls:
        req["calls"] = [[iso(d), p, "ONE_TIME"] for d, p in calls]
    return fk.value(req)


# ------------------------------------------------------------------ generic draws

def coupon_8ths(rng: random.Random, lo: float, hi: float) -> float:
    return round(rng.uniform(lo, hi) * 8) / 8


def frac_str(c: float) -> str:
    """4.125 -> '4 1/8'."""
    whole, rest = int(c), Fraction(c - int(c)).limit_denominator(8)
    return f"{whole} {rest.numerator}/{rest.denominator}" if rest else f"{whole}"


def draw_treasury(rng: random.Random, settle: date, min_years=1.5, max_years=26.5):
    eom = rng.random() < 0.35
    years = rng.uniform(min_years, max_years)
    m = settle + timedelta(days=int(years * 365.25))
    maturity = date(m.year, m.month, calendar.monthrange(m.year, m.month)[1] if eom else 15)
    if maturity.month == 2 and eom:  # Feb month-end coupons make 30/360 and EOM rules murky
        maturity = date(maturity.year, 3, 31)
    return coupon_8ths(rng, 0.5, 5.25), maturity


def treasury_kind(issue: date, maturity: date) -> tuple[str, str]:
    """(label, valuation-service product type): notes are issued for 10 years or less."""
    if (maturity - issue).days <= 10 * 366:
        return "US Treasury note", "TREASURY_NOTE"
    return "US Treasury bond", "TREASURY_BOND"


def draw_corporate(rng: random.Random, settle: date, min_years=2.0, max_years=25.0):
    years = rng.uniform(min_years, max_years)
    m = settle + timedelta(days=int(years * 365.25))
    maturity = date(m.year, m.month, rng.randint(1, 27))
    return round(rng.uniform(2.0, 8.0) * 20) / 20, maturity


def not_on_coupon(b: Bond) -> bool:
    return b.settle != b.prev and (b.next - b.settle).days > 1


def issue_for(maturity: date, settle: date, freq=2, back=None, rng=None) -> date:
    """A coupon date a few periods before settlement, used as the issue/dated date."""
    k = back if back is not None else rng.randint(1, 6)
    cds = coupon_dates(maturity, freq, settle)
    return add_months(cds[0], -(12 // freq) * (k - 1), is_eom(maturity))


def keep_distinct(inst_outputs: list[Output], answers: dict, variants: dict) -> dict:
    """Drop variant outputs within tolerance of the answer, and variants left empty."""
    tol = {o.name: o for o in inst_outputs}
    out = {}
    for vname, alt in variants.items():
        kept = {}
        for k, v in alt.items():
            a = answers[k]
            if isinstance(a, str):
                if v != a:
                    kept[k] = v
            elif abs(v - a) > tol[k].tolerance.allowance(a, tol[k].unit):
                kept[k] = v
        if kept:
            out[vname] = kept
    return out


def bp(v):
    return Tolerance("bp", v)


def ab(v):
    return Tolerance("absolute", v)


def rel(v):
    return Tolerance("relative", v)


DC_TEXT = {"act/act-icma": "Actual/Actual (ICMA)", "30/360-us": "30/360 US (bond basis)"}
OTHER_DC = {"act/act-icma": "30/360-us", "30/360-us": "act/act-icma"}


def fixed_draw(rng):
    """settlement, label, day count, service product type, coupon, maturity, issue date."""
    settle = business_date(rng, date(2025, 1, 2), LAST_SETTLE)
    if rng.random() < 0.5:
        coupon, maturity = draw_treasury(rng, settle)
        issue = issue_for(maturity, settle, rng=rng)
        label, product = treasury_kind(issue, maturity)
        return settle, label, "act/act-icma", product, coupon, maturity, issue
    coupon, maturity = draw_corporate(rng, settle)
    issue = issue_for(maturity, settle, rng=rng)
    return settle, "US corporate bond", "30/360-us", "CORP_BOND", coupon, maturity, issue


# ================================================================== 1. accrued interest (L1)

def build_accrued(rng: random.Random, iid: str) -> Instance:
    settle, kind, dc, product, coupon, maturity, issue = fixed_draw(rng)
    b = Bond(coupon, maturity, settle, dc)
    if not not_on_coupon(b):
        raise Redraw("settles on a coupon date")
    face = rng.choice([250_000, 1_000_000, 2_500_000, 5_000_000, 10_000_000])
    vs = vs_fixed(product, coupon, issue, maturity, settle, dc, 100.0, face, ["ACCRUED_INTEREST"])
    vs_ai = fk.measure(vs, "ACCRUED_INTEREST")

    qb = ql_bond(coupon, maturity, settle, dc)
    q_days = QL_DC[dc]().dayCount(qd(b.prev), qd(settle))
    q_ai = qb.accruedAmount(qd(settle))

    outputs = [
        Output("accrued_days", "days", ab(0.5), "days of interest accrued, last coupon date to settlement"),
        Output("accrued_interest", "per 100 face", ab(0.0001), "accrued interest per 100 face"),
        Output("accrued_amount", "USD", ab(0.01), "accrued interest in dollars for the face amount held"),
    ]
    answers = {"accrued_days": b.days, "accrued_interest": vs_ai / face * 100, "accrued_amount": vs_ai}
    check = {"accrued_days": q_days, "accrued_interest": q_ai, "accrued_amount": q_ai * face / 100}
    variants = {}
    for vname, vdc in ((f"daycount-{OTHER_DC[dc].replace('/', '-')}", OTHER_DC[dc]),
                       ("daycount-act-360", "act/360"), ("daycount-act-365", "act/365")):
        n, fr = accrual(vdc, b.prev, b.next, settle, 2)
        variants[vname] = {"accrued_days": n, "accrued_interest": coupon / 2 * fr,
                           "accrued_amount": coupon / 2 * fr * face / 100}
    return Instance(
        iid, AREA, 1, "bonds.accrued-interest",
        instrument={"type": kind, "coupon_rate_pct": coupon, "coupon_frequency": "semiannual",
                    "maturity_date": iso(maturity), "issue_date": iso(issue),
                    "day_count": DC_TEXT[dc], "coupon_dates": "unadjusted, on the maturity day-of-month"
                    + (" (month-end)" if is_eom(maturity) else ""), "ex_coupon": "none"},
        market={"settlement_date": iso(settle), "face_amount_usd": face},
        question=("Compute the accrued interest at settlement: the number of days accrued under the "
                  "bond's day count (accrued_days), the accrued interest per 100 face "
                  "(accrued_interest) and the accrued interest in dollars on the face amount held "
                  "(accrued_amount)."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[(f"answers: own day count (accrued_days); {VS} ACCRUED_INTEREST (accrued_interest, "
                 "accrued_amount)"),
                 "check: QuantLib DayCounter.dayCount and FixedRateBond.accruedAmount"],
    )


# ================================================================== 2. T-bill yields (L1)

def build_tbill(rng: random.Random, iid: str) -> Instance:
    # valuation-service's BOND_EQUIVALENT_YIELD is the simple 365-day form, which is Treasury's
    # investment rate only up to a half-year; longer bills would need the quadratic form.
    settle = business_date(rng, date(2025, 1, 2), LAST_SETTLE)
    weeks = rng.choice([4, 6, 8, 13, 17, 26])
    issue = settle - timedelta(days=rng.randrange(0, 7 * weeks - 6))
    while issue.weekday() != 3:  # bills issue on Thursdays
        issue -= timedelta(1)
    maturity = issue + timedelta(weeks=weeks)
    t = (maturity - settle).days
    if t < 5 or t > 182:
        raise Redraw("bill term out of range")
    d_pct = round(rng.uniform(0.5, 5.5) / 0.005) * 0.005
    d = d_pct / 100
    price = 100 * (1 - d * t / 360)
    mmy = 360 * d / (360 - d * t)
    vs = fk.value({"product_type": "TBILL", "issue_date": iso(issue), "maturity_date": iso(maturity),
                       "settlement": iso(settle), "clean_price": round(price, 12), "face": FACE_1MM,
                       "measures": ["BOND_EQUIVALENT_YIELD", "DISCOUNT_YIELD"]})
    # exact rational arithmetic for the check
    dq = Fraction(str(d_pct)) / 100
    pq = 100 * (1 - dq * t / 360)
    outputs = [
        Output("price", "per 100 face", ab(0.0001), "dollar price per 100 face"),
        Output("bond_equivalent_yield", "%", bp(0.1), "bond-equivalent (investment) yield"),
        Output("money_market_yield", "%", bp(0.1), "money-market (CD-equivalent, actual/360) yield"),
    ]
    answers = {"price": price, "bond_equivalent_yield": fk.measure(vs, "BOND_EQUIVALENT_YIELD") * 100,
               "money_market_yield": mmy * 100}
    check = {"price": float(pq), "bond_equivalent_yield": float(365 * dq / (360 - dq * t)) * 100,
             "money_market_yield": float((100 / pq - 1) * Fraction(360, t)) * 100}
    p365 = 100 * (1 - d * t / 365)
    variants = {
        "price-on-365-basis": {"price": p365, "bond_equivalent_yield": (100 / p365 - 1) * 365 / t * 100,
                               "money_market_yield": (100 / p365 - 1) * 360 / t * 100},
        "discount-rate-as-yield": {"bond_equivalent_yield": d_pct, "money_market_yield": d_pct},
        "bey-on-360-basis": {"bond_equivalent_yield": mmy * 100},
        "mmy-on-365-basis": {"money_market_yield": 365 * d / (360 - d * t) * 100},
    }
    return Instance(
        iid, AREA, 1, "bonds.tbill-yields",
        instrument={"type": "US Treasury bill", "issue_date": iso(issue), "maturity_date": iso(maturity),
                    "original_term_weeks": weeks, "face_value": 100},
        market={"settlement_date": iso(settle), "discount_rate_pct": d_pct,
                "quote_basis": "bank discount, actual/360"},
        question=("The bill is quoted at the given discount rate for the given settlement date. "
                  "Compute its dollar price per 100 face (price), its bond-equivalent yield as "
                  "Treasury publishes it (the investment rate, bond_equivalent_yield) and its "
                  "money-market yield on an actual/360 basis (money_market_yield)."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[("answers: own discount formula (price), own 360d/(360-dt) (money_market_yield), "
                 f"{VS} BOND_EQUIVALENT_YIELD (bond_equivalent_yield)"),
                 ("check: exact fractions: price = 100(1-dt/360), BEY = 365d/(360-dt), "
                 "MMY = (100/P-1)*360/t")],
    )


# ================================================================== 3. price from yield (L2)



def build_price_from_yield(rng: random.Random, iid: str) -> Instance:
    settle, kind, dc, product, coupon, maturity, issue = fixed_draw(rng)
    b = Bond(coupon, maturity, settle, dc)
    if not not_on_coupon(b) or b.n < 3:
        raise Redraw("degenerate draw")
    y_pct = round(max(0.25, coupon + rng.uniform(-2.0, 2.0)), 3)
    y = y_pct / 100
    dirty = b.dirty(y)
    clean = dirty - b.accrued
    vs = vs_fixed(product, coupon, issue, maturity, settle, dc, clean, FACE_1MM,
                  ["ACCRUED_INTEREST", "DIRTY_PRICE", "YIELD_TO_MATURITY"])
    # valuation-service takes a price, not a yield: our clean price must give back the yield
    if abs(fk.measure(vs, "YIELD_TO_MATURITY") - y) > 1e-7:
        raise Redraw("valuation-service yield round trip")
    qb = ql_bond(coupon, maturity, settle, dc)
    ir = ql.InterestRate(y, QL_DC[dc](), ql.Compounded, ql.Semiannual)
    outputs = [
        Output("clean_price", "per 100 face", ab(0.001), "clean price per 100 face"),
        Output("accrued_interest", "per 100 face", ab(0.0001), "accrued interest per 100 face"),
        Output("dirty_price", "per 100 face", ab(0.001), "dirty (full) price per 100 face"),
    ]
    answers = {"clean_price": clean, "accrued_interest": fk.measure(vs, "ACCRUED_INTEREST") / FACE_1MM * 100,
               "dirty_price": fk.measure(vs, "DIRTY_PRICE")}
    check = {"clean_price": ql.BondFunctions.cleanPrice(qb, ir, qd(settle)),
             "accrued_interest": qb.accruedAmount(qd(settle)),
             "dirty_price": ql.BondFunctions.cleanPrice(qb, ir, qd(settle)) + qb.accruedAmount(qd(settle))}
    ob = Bond(coupon, maturity, settle, OTHER_DC[dc])
    variants = {
        "annual-not-semiannual": {"clean_price": b.dirty(y, comp=1) - b.accrued, "dirty_price": b.dirty(y, comp=1)},
        f"daycount-{OTHER_DC[dc].replace('/', '-')}": {
            "clean_price": ob.dirty(y) - ob.accrued, "accrued_interest": ob.accrued, "dirty_price": ob.dirty(y)},
        "clean-vs-dirty": {"clean_price": dirty, "dirty_price": dirty + b.accrued},
    }
    return Instance(
        iid, AREA, 2, "bonds.price-from-yield",
        instrument={"type": kind,
                    "coupon_rate_pct": coupon, "coupon_frequency": "semiannual",
                    "maturity_date": iso(maturity), "issue_date": iso(issue), "day_count": DC_TEXT[dc],
                    "coupon_dates": "unadjusted", "redemption": 100},
        market={"settlement_date": iso(settle), "yield_to_maturity_pct": y_pct,
                "yield_convention": "street convention, semiannual compounding; the first period is "
                                    "the fraction of a coupon period from settlement to the next coupon "
                                    "under the bond's day count"},
        question=("Price the bond at the given yield to maturity for the given settlement date: the "
                  "clean price (clean_price), the accrued interest (accrued_interest) and the dirty "
                  "price (dirty_price), all per 100 face."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[("answers: own street-convention price (clean_price); "
                 f"{VS} ACCRUED_INTEREST and DIRTY_PRICE at that clean price, whose "
                 "YIELD_TO_MATURITY must give back the yield"),
                 "check: QuantLib BondFunctions.cleanPrice (+ FixedRateBond.accruedAmount for dirty)"],
    )


# ================================================================== 4. yield and risk (L2)

def build_yield_risk(rng: random.Random, iid: str) -> Instance:
    settle, kind, dc, product, coupon, maturity, issue = fixed_draw(rng)
    b = Bond(coupon, maturity, settle, dc)
    if not not_on_coupon(b) or b.n < 3:
        raise Redraw("degenerate draw")
    y0 = max(0.25, coupon + rng.uniform(-2.0, 2.0)) / 100
    clean = round(b.dirty(y0) - b.accrued, 3)
    names = {"YIELD_TO_MATURITY": "yield_to_maturity", "MACAULAY_DURATION": "macaulay_duration",
             "MODIFIED_DURATION": "modified_duration", "CONVEXITY": "convexity", "DV01": "dv01"}
    vs = vs_fixed(product, coupon, issue, maturity, settle, dc, clean, FACE_1MM, list(names))
    answers = {v: fk.measure(vs, k) for k, v in names.items()}
    answers["yield_to_maturity"] *= 100
    qb = ql_bond(coupon, maturity, settle, dc)
    qy = ql_yield(qb, clean, settle, dc)
    qr = ql_risk(qb, qy, settle, dc)
    check = {"yield_to_maturity": qy * 100, "macaulay_duration": qr["macaulay"],
             "modified_duration": qr["modified"], "convexity": qr["convexity"], "dv01": qr["dv01"]}
    outputs = [
        Output("yield_to_maturity", "%", bp(0.1), "yield to maturity, street convention, semiannual"),
        Output("macaulay_duration", "years", ab(0.001), "Macaulay duration"),
        Output("modified_duration", "years", ab(0.001), "modified duration"),
        Output("convexity", "years^2", rel(1e-3), "convexity: (1/dirty price) x second derivative "
               "of dirty price with respect to the semiannual yield"),
        Output("dv01", "USD per 1mm face", rel(1e-3),
               "dollar value of a 1bp rise in yield for 1,000,000 face"),
    ]

    def alt(bond, clean_or_dirty, comp=None, dirty_given=False):
        yy = bond.yield_from_clean(clean_or_dirty, comp, dirty_given)
        r = bond.risk(yy, comp)
        return {"yield_to_maturity": yy * 100, "macaulay_duration": r["macaulay"],
                "modified_duration": r["modified"], "convexity": r["convexity"], "dv01": r["dv01"]}
    variants = {"annual-not-semiannual": alt(b, clean, comp=1),
                "clean-vs-dirty": alt(b, clean, dirty_given=True),
                f"daycount-{OTHER_DC[dc].replace('/', '-')}": alt(Bond(coupon, maturity, settle, OTHER_DC[dc]),
                                                                  clean)}
    return Instance(
        iid, AREA, 2, "bonds.yield-and-risk",
        instrument={"type": kind,
                    "coupon_rate_pct": coupon, "coupon_frequency": "semiannual",
                    "maturity_date": iso(maturity), "issue_date": iso(issue), "day_count": DC_TEXT[dc],
                    "coupon_dates": "unadjusted", "redemption": 100},
        market={"settlement_date": iso(settle), "clean_price": clean,
                "yield_convention": "street convention, semiannual compounding; the first period is "
                                    "the fraction of a coupon period from settlement to the next coupon "
                                    "under the bond's day count"},
        question=("From the clean price, compute the yield to maturity (yield_to_maturity), then at that "
                  "yield the Macaulay duration (macaulay_duration) and modified duration "
                  "(modified_duration) in years, the convexity (convexity) and the DV01 for 1,000,000 "
                  "face (dv01). Time to each cash flow is measured in coupon periods from settlement "
                  "(the first one fractional) divided by 2."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[(f"answers: {VS} YIELD_TO_MATURITY, MACAULAY_DURATION, MODIFIED_DURATION, CONVEXITY, "
                 "DV01 (position of 1,000,000 face)"),
                 ("check: QuantLib BondFunctions.bondYield, duration (Macaulay, Modified), convexity; "
                 "DV01 by a central 1bp bump of the QuantLib dirty price")],
    )


# ================================================================== 5. TIPS (L3)

def ref_cpi(d: date, cpi: dict, lag=3) -> float:
    """Reference CPI for d: CPI(m-lag) interpolated toward CPI(m-lag+1) by (day-1)/days in month."""
    m3 = add_months(date(d.year, d.month, 1), -lag)
    m2 = add_months(date(d.year, d.month, 1), -lag + 1)
    dim = calendar.monthrange(d.year, d.month)[1]
    a, b = cpi[(m3.year, m3.month)], cpi[(m2.year, m2.month)]
    return a + (d.day - 1) / dim * (b - a)


def round_half_up(x, places: int) -> float:
    q = Fraction(str(x)) if not isinstance(x, Fraction) else x
    scale = 10 ** places
    return float(Fraction(math.floor(q * scale + Fraction(1, 2)), scale))


def build_tips(rng: random.Random, iid: str) -> Instance:
    settle = business_date(rng, date(2025, 3, 3), LAST_SETTLE)
    cycle = rng.choice([(1, 7), (4, 10)])
    years = rng.randint(2, 28)
    m = settle.year + years
    maturity = date(m, rng.choice(cycle), 15)
    coupon = coupon_8ths(rng, 0.125, 2.5)
    # dated date: a coupon date 1-8 years before settlement
    cds = coupon_dates(maturity, 2, settle)
    dated = add_months(cds[0], -6 * rng.randint(0, 15))
    # synthetic CPI-U NSA path from 3 months before the dated date to settlement
    start = add_months(date(dated.year, dated.month, 1), -4)
    end = add_months(date(settle.year, settle.month, 1), -1)
    cpi, level, mo = {}, rng.uniform(290.0, 320.0), start
    while mo <= end:
        cpi[(mo.year, mo.month)] = round(level, 3)
        level *= 1 + rng.gauss(0.0022, 0.0025)
        mo = add_months(mo, 1)
    base = round_half_up(Fraction(str(ref_cpi(dated, cpi))), 5)
    b = Bond(coupon, maturity, settle, "act/act-icma")
    if not not_on_coupon(b):
        raise Redraw("settles on a coupon date")
    rc = round_half_up(Fraction(ref_cpi(settle, cpi)), 5)
    ir = round_half_up(Fraction(str(rc)) / Fraction(str(base)), 5)
    if ir <= 1.0:
        raise Redraw("deflation draw: valuation-service floors adjusted principal")
    face = rng.choice([1_000_000, 2_000_000, 5_000_000, 10_000_000])
    clean = round(rng.uniform(92, 104), 3)
    table_from = add_months(date(settle.year, settle.month, 1), -6)
    table = {f"{y:04d}-{mm:02d}": v for (y, mm), v in sorted(cpi.items()) if date(y, mm, 1) >= table_from}
    vs = fk.value({"product_type": "TIPS", "coupon": coupon, "frequency": 2, "day_count": "ACT_ACT_ICMA",
                       "issue_date": iso(dated), "maturity_date": iso(maturity), "settlement": iso(settle),
                       "clean_price": clean, "face": face, "base_cpi": base,
                       "cpi": [[y, mm, v] for (y, mm), v in sorted(cpi.items()) if date(y, mm, 1) >= table_from],
                       "measures": ["REFERENCE_CPI", "INDEX_RATIO", "INFLATION_ADJUSTED_PRINCIPAL",
                                 "ACCRUED_INTEREST"]})
    # check: QuantLib's lagged, linearly interpolated CPI fixing, exact-fraction rounding
    ql.Settings.instance().evaluationDate = qd(settle)
    idx = ql.USCPI()
    idx.clearFixings()  # fixings are global per index name
    for (y, mm), v in cpi.items():
        idx.addFixing(ql.Date(1, mm, y), v)
    q_rc = round_half_up(Fraction(ql.CPI.laggedFixing(idx, qd(settle), ql.Period(3, ql.Months), ql.CPI.Linear)), 5)
    q_ir = round_half_up(Fraction(str(q_rc)) / Fraction(str(base)), 5)
    q_ai = ql_bond(coupon, maturity, settle, "act/act-icma").accruedAmount(qd(settle))
    outputs = [
        Output("reference_cpi", "index points", ab(0.00002), "reference CPI for the settlement date"),
        Output("index_ratio", "ratio", ab(0.000005), "index ratio for the settlement date"),
        Output("inflation_adjusted_principal", "USD", ab(0.01),
               "inflation-adjusted principal of the face amount held"),
        Output("accrued_interest", "USD", ab(0.01),
               "inflation-adjusted accrued interest on the face amount held"),
    ]
    answers = {"reference_cpi": fk.measure(vs, "REFERENCE_CPI"), "index_ratio": fk.measure(vs, "INDEX_RATIO"),
               "inflation_adjusted_principal": fk.measure(vs, "INFLATION_ADJUSTED_PRINCIPAL") * face / 100,
               "accrued_interest": fk.measure(vs, "ACCRUED_INTEREST")}
    check = {"reference_cpi": q_rc, "index_ratio": q_ir, "inflation_adjusted_principal": face * q_ir,
             "accrued_interest": round(q_ai * q_ir * face / 100, 10)}

    def alt(rcv):
        rr = round_half_up(Fraction(str(round_half_up(Fraction(rcv), 5))) / Fraction(str(base)), 5)
        return {"reference_cpi": round_half_up(Fraction(rcv), 5), "index_ratio": rr,
                "inflation_adjusted_principal": face * rr, "accrued_interest": b.accrued * rr * face / 100}
    m3 = add_months(date(settle.year, settle.month, 1), -3)
    variants = {
        "no-interpolation": alt(cpi[(m3.year, m3.month)]),
        "lag-2-months": alt(ref_cpi(settle, cpi, lag=2)) if add_months(date(settle.year, settle.month, 1), -1)
        <= end else {},
        "accrued-not-inflation-adjusted": {"accrued_interest": b.accrued * face / 100},
        "unrounded-index-ratio": {"index_ratio": ref_cpi(settle, cpi) / base,
                                  "inflation_adjusted_principal": face * ref_cpi(settle, cpi) / base,
                                  "accrued_interest": b.accrued * ref_cpi(settle, cpi) / base * face / 100},
    }
    return Instance(
        iid, AREA, 3, "bonds.tips-inflation",
        instrument={"type": "US Treasury Inflation-Protected Security (TIPS)", "coupon_rate_pct": coupon,
                    "coupon_frequency": "semiannual", "maturity_date": iso(maturity),
                    "dated_date": iso(dated), "reference_cpi_dated_date": base,
                    "inflation_index": "CPI-U, non-seasonally adjusted",
                    "rounding": "reference CPI and index ratio each rounded to 5 decimals "
                                "(31 CFR 356 Appendix B)"},
        market={"settlement_date": iso(settle), "face_amount_usd": face, "cpi_u_nsa": table},
        question=("For the given settlement date compute the reference CPI (reference_cpi), the index "
                  "ratio (index_ratio), the inflation-adjusted principal of the face amount held "
                  "(inflation_adjusted_principal) and the inflation-adjusted accrued interest on it "
                  "(accrued_interest)."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, {k: v for k, v in variants.items() if v}),
        sources=[(f"answers: {VS} REFERENCE_CPI, INDEX_RATIO, INFLATION_ADJUSTED_PRINCIPAL (per 100, "
                 "scaled to the face), ACCRUED_INTEREST"),
                 ("check: QuantLib CPI.laggedFixing (USCPI, 3-month lag, linear) with exact-fraction "
                 "Appendix B rounding; FixedRateBond.accruedAmount x index ratio")],
    )


# ================================================================== 6. Treasury FRN with lockout (L3)

def frn_dates(rng: random.Random):
    """A quarterly Treasury FRN accrual period (Jan/Apr/Jul/Oct month-ends)."""
    y = rng.randint(2025, 2028)
    q = rng.choice([1, 4, 7, 10])
    start = date(y, q, calendar.monthrange(y, q)[1])
    end = add_months(start, 3, eom=True)
    return start, end


def mmy_of(d_pct: float, term_days: int) -> float:
    d = d_pct / 100
    return 360 * d / (360 - d * term_days)


def build_frn(rng: random.Random, iid: str) -> Instance:
    start, end = frn_dates(rng)
    holidays = holiday_list(start - timedelta(40), end + timedelta(10))
    hs = set(holidays)
    # weekly 13-week bill auctions: Monday (Tuesday if Monday is a holiday); issue Thursday
    auctions = []
    mon = start - timedelta(days=start.weekday()) - timedelta(weeks=2)
    rate = round(rng.uniform(0.8, 5.2) / 0.005) * 0.005
    while mon <= end:
        a = mon if mon not in hs else mon + timedelta(1)
        issue = mon + timedelta(3)
        rate = max(0.05, round((rate + rng.gauss(0, 0.03)) / 0.005) * 0.005)
        auctions.append((a, round(rate, 3), issue, issue + timedelta(91)))
        mon += timedelta(7)
    spread = round(rng.uniform(-0.075, 0.25) / 0.001) * 0.001  # percent
    lock_start = add_business_days(end, -2, hs)
    settle = business_date(rng, start + timedelta(5), lock_start - timedelta(3), hs)
    if settle >= lock_start or settle > LAST_SETTLE:
        raise Redraw("settles in the lockout or past the service calendar")

    def rate_on(day: date, lag=1, lockout=True, conv=mmy_of):
        if lockout and day >= lock_start:
            day = lock_start - timedelta(1)
        eff = [x for x in auctions if x[0] + timedelta(lag) <= day]
        a = eff[-1]
        return conv(a[1], (a[3] - a[2]).days) + spread / 100

    def total(upto: date, **kw):
        s, d = 0.0, start
        while d < upto:
            s += max(rate_on(d, **kw), 0.0) / 360 * 100
            d += timedelta(1)
        return s

    pay, ai = total(end), total(settle)
    idx_settle = (rate_on(settle) - spread / 100) * 100

    # check: piecewise-constant intervals with exact fractions and numpy business days
    lock_np = np_busday(end, -2, holidays, roll="backward")

    def check_total(upto: date) -> Fraction:
        pieces = []
        for i, (a, r, iss, mat) in enumerate(auctions):
            lo = a + timedelta(1)
            hi = auctions[i + 1][0] + timedelta(1) if i + 1 < len(auctions) else end + timedelta(1)
            dq = Fraction(str(r)) / 100
            t = (mat - iss).days
            pieces.append((lo, hi, 360 * dq / (360 - dq * t) + Fraction(str(spread)) / 100))
        freeze = next(p[2] for p in pieces if p[0] <= lock_np - timedelta(1) < p[1])
        acc = Fraction(0)
        for lo, hi, rr in pieces:
            lo2, hi2 = max(lo, start), min(hi, upto, lock_np)
            if hi2 > lo2:
                acc += max(rr, 0) * (hi2 - lo2).days
        if upto > lock_np:
            acc += max(freeze, 0) * (upto - lock_np).days
        return acc / 360 * 100

    def idx_check(day: date) -> float:
        a = max((x for x in auctions if x[0] < day), key=lambda x: x[0])
        dq = Fraction(str(a[1])) / 100
        return float(360 * dq / (360 - dq * (a[3] - a[2]).days)) * 100

    vs = fk.value({"product_type": "TREASURY_FRN", "frequency": 4, "issue_date": iso(start),
                       "maturity_date": iso(add_months(start, 24, eom=True)), "settlement": iso(settle),
                       "clean_price": 100.0, "face": FACE_1MM, "spread_bps": round(spread * 100, 6),
                       "fixings": [[iso(a), r, iso(i), iso(m)] for a, r, i, m in auctions],
                       "measures": ["ACCRUED_INTEREST"]})
    outputs = [
        Output("index_rate_at_settlement", "%", bp(0.01),
               "money-market yield of the 13-week bill index in effect on the settlement date"),
        Output("accrued_interest", "per 100 face", ab(0.00005), "accrued interest at settlement per 100 face"),
        Output("interest_payment", "per 100 face", ab(0.00005),
               "interest paid for the whole accrual period per 100 face"),
    ]
    answers = {"index_rate_at_settlement": idx_settle, "accrued_interest": ai, "interest_payment": pay}
    check = {"index_rate_at_settlement": idx_check(settle), "accrued_interest": float(check_total(settle)),
             "interest_payment": float(check_total(end))}
    variants = {
        "rate-effective-on-auction-date": {
            "index_rate_at_settlement": (rate_on(settle, lag=0) - spread / 100) * 100,
            "accrued_interest": total(settle, lag=0), "interest_payment": total(end, lag=0)},
        "no-lockout": {"interest_payment": total(end, lockout=False)},
        "discount-rate-not-mmy": {
            "index_rate_at_settlement": (rate_on(settle, conv=lambda r, t: r / 100) - spread / 100) * 100,
            "accrued_interest": total(settle, conv=lambda r, t: r / 100),
            "interest_payment": total(end, conv=lambda r, t: r / 100)},
        "act-365": {"accrued_interest": ai * 360 / 365, "interest_payment": pay * 360 / 365},
    }
    vs_ai = fk.measure(vs, "ACCRUED_INTEREST")
    return Instance(
        iid, AREA, 3, "bonds.frn-lockout",
        instrument={
            "type": "US Treasury floating rate note", "spread_pct": spread,
            "accrual_period_start": iso(start), "interest_payment_date": iso(end),
            "index": "13-week Treasury bill auction high rate (bank-discount basis), converted to a "
                     "money-market yield 360*d/(360 - d*t), t = the bill's days from issue to maturity",
            "rate_reset": "a new index rate takes effect on the calendar day after its auction and stays "
                          "in effect through the day of the next auction",
            "accrual": "daily: each calendar day accrues (index rate + spread)/360 per unit of face, "
                       "simple (not compounded), floored at zero",
            "lockout": "for each day from the second business day before the interest payment date up to "
                       "the payment date, the index rate is the one in effect on the day before that "
                       "second business day",
        },
        market={"settlement_date": iso(settle),
                "bill_auctions": [{"auction_date": iso(a), "high_rate_pct": r, "issue_date": iso(i),
                                   "maturity_date": iso(m)} for a, r, i, m in auctions],
                "holidays": [iso(h) for h in holidays],
                "business_days": "Monday-Friday except the listed holidays"},
        question=("Compute the index rate (money-market yield) in effect on the settlement date "
                  "(index_rate_at_settlement), the accrued interest per 100 face from the accrual period "
                  "start up to (not including) the settlement date (accrued_interest), and the interest "
                  "paid per 100 face on the interest payment date for the whole period "
                  "(interest_payment)."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[("answers: own day-by-day accrual (Treasury rule: rate effective the day after the "
                 "auction, two-business-day lockout)"),
                 ("check: exact-fraction piecewise intervals per auction, lockout start from "
                 "numpy.busday_offset"),
                 (f"not used: {VS} ACCRUED_INTEREST = {vs_ai!r} (per 100; applies each fixing from its "
                 "auction date, see variant rate-effective-on-auction-date)")],
    )


# ================================================================== 7. callable yield to worst (L3)

def build_callable(rng: random.Random, iid: str) -> Instance:
    settle = business_date(rng, date(2025, 1, 2), LAST_SETTLE)
    coupon, maturity = draw_corporate(rng, settle, min_years=5.0, max_years=20.0)
    cds = coupon_dates(maturity, 2, settle)[1:]
    b = Bond(coupon, maturity, settle, "30/360-us")
    if not not_on_coupon(b):
        raise Redraw("settles on a coupon date")
    # three discrete (ONE_TIME, non-make-whole) calls on coupon dates, first one >= 1 year out
    eligible = [d for d in cds[:-2] if (d - settle).days >= 366]
    first = rng.randrange(0, min(len(eligible) - 4, 8))
    gap = rng.choice([2, 2, 4])
    call_dates = [eligible[first + gap * i] for i in range(3) if first + gap * i < len(eligible)]
    if len(call_dates) < 3:
        raise Redraw("too few call dates")
    prem = round(coupon / 2 * rng.choice([0.5, 1.0]), 3)
    prices = [round(100 + prem, 3), round(100 + prem / 2, 3), 100.0]
    calls = list(zip(call_dates, prices))
    y0 = max(0.5, coupon + rng.uniform(-2.5, 1.5)) / 100
    clean = round(b.dirty(y0) - b.accrued, 3)
    own = [Bond(coupon, d, settle, "30/360-us", redemption=p).yield_from_clean(clean) for d, p in calls]
    if not all(0.005 < v < 0.12 for v in own):  # realistic yields only (rates 0.5-12%)
        raise Redraw("unrealistic yield to call")
    issue = issue_for(maturity, settle, rng=rng)
    vs = vs_fixed("CORP_BOND", coupon, issue, maturity, settle, "30/360-us", clean, FACE_1MM,
                  ["YIELD_TO_MATURITY", "YIELD_TO_WORST"], calls=calls)
    vs_calls = {c[0]: c[2] for c in vs["call_yields"]}
    names = [f"yield_to_call_{i + 1}" for i in range(3)]
    answers = {n: vs_calls[iso(d)] * 100 for n, d in zip(names, call_dates)}
    answers["yield_to_maturity"] = fk.measure(vs, "YIELD_TO_MATURITY") * 100
    answers["yield_to_worst"] = fk.measure(vs, "YIELD_TO_WORST") * 100
    answers["worst_date"] = vs["yield_to_worst_date"]
    if not all(0.0 < v < 12.0 for k, v in answers.items() if k != "worst_date"):
        raise Redraw("unrealistic yield")
    check = {}
    for n, (d, p) in zip(names, calls):
        check[n] = ql_yield(ql_bond(coupon, d, settle, "30/360-us", redemption=p), clean, settle,
                            "30/360-us") * 100
    check["yield_to_maturity"] = ql_yield(ql_bond(coupon, maturity, settle, "30/360-us"), clean, settle,
                                          "30/360-us") * 100
    cands = [(check[n], d) for n, (d, _) in zip(names, calls)] + [(check["yield_to_maturity"], maturity)]
    worst = min(cands, key=lambda x: (x[0], x[1]))
    check["yield_to_worst"], check["worst_date"] = worst[0], iso(worst[1])

    def alt(dc=None, comp=None, dirty_given=False):
        dc = dc or "30/360-us"
        out = {}
        for n, (d, p) in zip(names, calls):
            out[n] = Bond(coupon, d, settle, dc, redemption=p).yield_from_clean(clean, comp, dirty_given) * 100
        out["yield_to_maturity"] = Bond(coupon, maturity, settle, dc).yield_from_clean(
            clean, comp, dirty_given) * 100
        ws = min([(out[n], d) for n, (d, _) in zip(names, calls)] + [(out["yield_to_maturity"], maturity)],
                 key=lambda x: (x[0], x[1]))
        out["yield_to_worst"], out["worst_date"] = ws[0], iso(ws[1])
        return out
    variants = {"daycount-act-act-icma": alt(dc="act/act-icma"), "annual-not-semiannual": alt(comp=1),
                "clean-vs-dirty": alt(dirty_given=True)}
    # a model that ignores the calls reports the yield to maturity as the yield to worst
    variants["ignore-calls"] = {"yield_to_worst": check["yield_to_maturity"], "worst_date": iso(maturity)}
    outputs = [Output(n, "%", bp(0.1), f"yield to the call on {iso(d)} at {p}") for n, (d, p) in zip(names, calls)]
    outputs += [Output("yield_to_maturity", "%", bp(0.1), "yield to maturity"),
                Output("yield_to_worst", "%", bp(0.1), "lowest of the yields to each call and to maturity"),
                Output("worst_date", "date", ab(0.5), "redemption date that gives the yield to worst")]
    return Instance(
        iid, AREA, 3, "bonds.callable-ytw",
        instrument={"type": "US corporate bond, fixed coupon, callable", "coupon_rate_pct": coupon,
                    "maturity_date": iso(maturity), "issue_date": iso(issue),
                    "call_schedule": [{"call_date": iso(d), "call_price": p, "type": "discrete (on this date "
                                       "only), not make-whole"} for d, p in calls]},
        market={"settlement_date": iso(settle), "clean_price": clean},
        question=("Using US corporate bond market conventions, compute the yield to each call date "
                  "(yield_to_call_1, _2, _3, in call-schedule order), the yield to maturity "
                  "(yield_to_maturity), the yield to worst (yield_to_worst) and the redemption date "
                  "that produces it (worst_date)."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[(f"answers: {VS} YIELD_TO_MATURITY, YIELD_TO_WORST, call_yields, yield_to_worst_date "
                 "(ONE_TIME calls)"),
                 ("check: QuantLib BondFunctions.bondYield on FixedRateBond truncated at each call date "
                 "with redemption = call price, Thirty360(USA), semiannual")],
    )


# ================================================================== 8. Treasury quote in 32nds (L4)

QUOTE = re.compile(r"^(\d+)-(\d{2})(\+|\s+(\d)/(\d))?$")


def parse_32nds(q: str) -> float:
    """'99-16+' -> 99.515625, '101-04 3/4' -> 101.1484375, '98-07' -> 98.21875."""
    m = QUOTE.match(q.strip())
    if not m:
        raise ValueError(q)
    ticks = int(m.group(2))
    extra = 0.5 if m.group(3) == "+" else (int(m.group(4)) / int(m.group(5)) if m.group(4) else 0.0)
    return int(m.group(1)) + (ticks + extra) / 32


def parse_32nds_check(q: str) -> Fraction:
    """Independent parser: tokenise, exact fractions."""
    s = q.strip().replace("+", " 1/2")
    handle, rest = s.split("-", 1)
    parts = rest.split()
    ticks = Fraction(int(parts[0][:2]))
    for p in parts[1:]:
        num, den = p.split("/")
        ticks += Fraction(int(num), int(den))
    return int(handle) + ticks / 32


def to_32nds(price: float, rng: random.Random) -> str:
    """A price on the 1/128 grid as a dealer quote, using '+' or 'n/4' for fractions of a 32nd."""
    handle = math.floor(price)
    t128 = round((price - handle) * 32 * 4)
    ticks, q = divmod(t128, 4)
    tail = {0: "", 1: " 1/4", 2: "+" if rng.random() < 0.8 else " 1/2", 3: " 3/4"}[q]
    return f"{handle}-{ticks:02d}{tail}"


def build_32nds(rng: random.Random, iid: str) -> Instance:
    trade = business_date(rng, date(2025, 1, 2), LAST_SETTLE - timedelta(5))
    holidays = holiday_list(trade - timedelta(10), trade + timedelta(20))
    hs = set(holidays)
    # bias toward trades just before a holiday so T+1 skips it
    if rng.random() < 0.4:
        nxt = [h for h in holiday_list(trade, trade + timedelta(400)) if h.weekday() < 5]
        if nxt:
            trade = add_business_days(nxt[0], -1, set(holiday_list(nxt[0] - timedelta(10), nxt[0])))
            holidays = holiday_list(trade - timedelta(10), trade + timedelta(20))
            hs = set(holidays)
    settle = add_business_days(trade, 1, hs)
    lines, target = [], None
    for i in range(rng.randint(4, 6)):
        coupon, maturity = draw_treasury(rng, settle, 2.0, 26.5)
        b = Bond(coupon, maturity, settle, "act/act-icma")
        y = max(0.3, rng.uniform(3.0, 5.0) + rng.uniform(-0.5, 0.5)) / 100
        bid = math.floor((b.dirty(y) - b.accrued) * 128) / 128
        ask = bid + rng.choice([1, 2, 4]) / 128
        lines.append((coupon, maturity, bid, ask))
    target = rng.randrange(len(lines))
    coupon, maturity, bid, ask = lines[target]
    b = Bond(coupon, maturity, settle, "act/act-icma")
    if not not_on_coupon(b) or b.n < 3 or len({(c, m) for c, m, _, _ in lines}) < len(lines):
        raise Redraw("degenerate draw")
    side = rng.choice(["bid", "ask"])
    px = bid if side == "bid" else ask
    bid_q, ask_q = to_32nds(bid, rng), to_32nds(ask, rng)
    quote = bid_q if side == "bid" else ask_q
    run = [f"UST RUN  {trade.strftime('%d-%b-%y').upper()}  14:05 ET   px in 32nds  (bid / ask)"]
    for i, (c, m, bq, aq) in enumerate(lines):
        bq_s, aq_s = (bid_q, ask_q) if i == target else (to_32nds(bq, rng), to_32nds(aq, rng))
        flag = "  *stale*" if i != target and rng.random() < 0.25 else ""
        run.append(f"T {frac_str(c):<6} {m.strftime('%m/%d/%y')}   {bq_s:>10} / {aq_s:<10}{flag}")
    face = rng.choice([1, 2, 5, 10, 25]) * 1_000_000
    issue = issue_for(maturity, settle, rng=rng)
    label, product = treasury_kind(issue, maturity)
    vs = vs_fixed(product, coupon, issue, maturity, settle, "act/act-icma", px, face,
                  ["YIELD_TO_MATURITY", "ACCRUED_INTEREST", "DIRTY_PRICE", "MARKET_VALUE"])
    qb = ql_bond(coupon, maturity, settle, "act/act-icma")
    pq = float(parse_32nds_check(quote))
    q_ai = qb.accruedAmount(qd(settle))
    q_settle = np_busday(trade, 1, holidays)
    outputs = [
        Output("clean_price", "per 100 face", ab(0.000001), "the quoted price as a decimal per 100 face"),
        Output("settlement_date", "date", ab(0.5), "regular settlement date"),
        Output("accrued_interest", "per 100 face", ab(0.0001), "accrued interest per 100 face"),
        Output("yield_to_maturity", "%", bp(0.1), "yield to maturity (street convention)"),
        Output("invoice_amount", "USD", ab(0.01), "total amount paid (clean plus accrued) for the face bought"),
    ]
    answers = {"clean_price": parse_32nds(quote), "settlement_date": iso(settle),
               "accrued_interest": fk.measure(vs, "ACCRUED_INTEREST") / face * 100,
               "yield_to_maturity": fk.measure(vs, "YIELD_TO_MATURITY") * 100,
               "invoice_amount": fk.measure(vs, "MARKET_VALUE")}
    check = {"clean_price": pq, "settlement_date": iso(q_settle), "accrued_interest": q_ai,
             "yield_to_maturity": ql_yield(qb, pq, settle, "act/act-icma") * 100,
             "invoice_amount": round((pq + q_ai) * face / 100, 8)}

    def alt(price=px, sd=settle):
        bb = Bond(coupon, maturity, sd, "act/act-icma")
        return {"clean_price": price, "settlement_date": iso(sd), "accrued_interest": bb.accrued,
                "yield_to_maturity": bb.yield_from_clean(price) * 100,
                "invoice_amount": (price + bb.accrued) * face / 100}
    variants = {"settle-T+0": alt(sd=trade), "settle-T+2": alt(sd=add_business_days(trade, 2, hs)),
                "ignore-holiday": alt(sd=np_busday(trade, 1, [])),
                "other-side": alt(price=ask if side == "bid" else bid),
                "dash-read-as-decimal": alt(price=float(quote.split("-")[0]) + int(quote.split("-")[1][:2]) / 100)}
    if "+" in quote or "/" in quote:
        variants["fraction-of-32nd-ignored"] = alt(price=math.floor(px * 32) / 32)
    return Instance(
        iid, AREA, 4, "bonds.treasury-32nds",
        instrument={"type": label, "coupon_rate_pct": coupon, "maturity_date": iso(maturity),
                    "issue_date": iso(issue)},
        market={"trade_date": iso(trade), "side": f"you {'sell at the bid' if side == 'bid' else 'buy at the offer'}",
                "face_amount_usd": face, "dealer_run": "\n".join(run),
                "holidays": [iso(h) for h in holidays]},
        question=(f"From the dealer run, find the quote for the T {frac_str(coupon)} of "
                  f"{maturity.strftime('%m/%d/%y')} and trade {face:,} face on the "
                  f"{'bid' if side == 'bid' else 'ask (offer)'} side for regular settlement. Give the "
                  "price as a decimal (clean_price), the settlement date (settlement_date), the "
                  "accrued interest per 100 face (accrued_interest), the yield to maturity "
                  "(yield_to_maturity) and the invoice amount in dollars (invoice_amount)."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[("answers: own 32nds parser and T+1 on the listed holidays; "
                 f"{VS} YIELD_TO_MATURITY, ACCRUED_INTEREST, MARKET_VALUE (invoice)"),
                 ("check: exact-fraction tokenising parser, numpy.busday_offset, QuantLib "
                 "BondFunctions.bondYield and FixedRateBond.accruedAmount")],
    )


for _t in (
    Template("bonds.accrued-interest", AREA, 1, build_accrued, "accrued days, per 100 and in dollars"),
    Template("bonds.tbill-yields", AREA, 1, build_tbill, "T-bill price, BEY and money-market yield"),
    Template("bonds.price-from-yield", AREA, 2, build_price_from_yield, "clean/dirty price from yield"),
    Template("bonds.yield-and-risk", AREA, 2, build_yield_risk, "yield, durations, convexity, DV01"),
    Template("bonds.tips-inflation", AREA, 3, build_tips, "TIPS reference CPI, index ratio, accrued"),
    Template("bonds.frn-lockout", AREA, 3, build_frn, "Treasury FRN accrual with 2-day lockout"),
    Template("bonds.callable-ytw", AREA, 3, build_callable, "yield to calls and yield to worst"),
    Template("bonds.treasury-32nds", AREA, 4, build_32nds, "Treasury quote in 32nds to yield and invoice"),
):
    register(Template(_t.name, _t.area, _t.level, retrying(_t.build), _t.description))
