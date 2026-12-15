"""Rates and FX templates: SOFR compounding and averages, curve bootstrap, FX crosses, spot
dates, forwards and messy quote tables.

Every answer is computed twice: `answers` by the plain-Python functions in this module, `check`
by QuantLib (OvernightIndexedCoupon, PiecewiseLogLinearDiscount, JointCalendar, InterestRate)
or, where QuantLib has nothing to offer, by a different formulation in exact fractions.

Conventions stated explicitly vs left implicit:
- sofr-compound (L2), sofr-averages (L2), curve-bootstrap (L2), fx-cross (L1), fx-cross-bidask
  (L2), fx-quotes-messy (L4): every convention is stated in the task.
- sofr-lookback (L3): the method (lookback without observation shift, or observation shift) and
  the number of lookback days are stated; how each one works (which fixings, which day weights,
  which day count annualises the rate) is left to market standard (ARRC / ISDA 2021 definitions).
- fx-spot-date (L3): the spot rule is implicit: T+2 (T+1 for USD/CAD); for a USD pair the
  intermediate day only needs to be a business day of the non-USD currency (a USD holiday on
  T+1 does not delay spot); a cross counts two business days in each of its currencies; the value
  date must be a business day in both currencies and in USD (rolled forward until it is). For
  USD/CAD the single day is counted on the joint USD+CAD calendar.
- fx-forward (L3): money-market day bases are implicit: ACT/360 for USD, EUR, JPY, CHF;
  ACT/365 for GBP, AUD, NZD, CAD.
"""
from __future__ import annotations

import calendar as _calendar
import math
import random
from datetime import date, timedelta
from fractions import Fraction
from itertools import groupby, pairwise

import QuantLib as ql

from ..core import Instance, Output, Template, Tolerance, register

AREA = "rates-fx"


# ---------------------------------------------------------------- shared helpers

def _iso(d: date) -> str:
    return d.isoformat()


def _qd(d: date) -> ql.Date:
    return ql.Date(d.day, d.month, d.year)


def _pd(d: ql.Date) -> date:
    return date(d.year(), d.month(), d.dayOfMonth())


def _is_bd(d: date, hols: set[date]) -> bool:
    return d.weekday() < 5 and d not in hols


def _roll_fwd(d: date, hols: set[date]) -> date:
    while not _is_bd(d, hols):
        d += timedelta(days=1)
    return d


def _add_bd(d: date, n: int, hols: set[date]) -> date:
    step = 1 if n >= 0 else -1
    for _ in range(abs(n)):
        d += timedelta(days=step)
        while not _is_bd(d, hols):
            d += timedelta(days=step)
    return d


def _bdays(a: date, b: date, hols: set[date]) -> list[date]:
    """Business days in [a, b)."""
    return [a + timedelta(days=k) for k in range((b - a).days) if _is_bd(a + timedelta(days=k), hols)]


def _add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, _calendar.monthrange(y, m)[1]))


def _ql_holidays(cal: ql.Calendar, a: date, b: date) -> list[date]:
    return [_pd(x) for x in ql.Calendar.holidayList(cal, _qd(a), _qd(b))]


def _bespoke(hols, name: str) -> ql.Calendar:
    cal = ql.BespokeCalendar(name)
    cal.addWeekend(ql.Saturday)
    cal.addWeekend(ql.Sunday)
    for h in hols:
        cal.addHoliday(_qd(h))
    return cal


class _EvalDate:
    """Set QuantLib's global evaluation date for a block, then restore it."""

    def __init__(self, d: date):
        self.d = d

    def __enter__(self):
        self.old = ql.Settings.instance().evaluationDate
        ql.Settings.instance().evaluationDate = _qd(self.d)

    def __exit__(self, *exc):
        ql.Settings.instance().evaluationDate = self.old


def _prune(outputs: list[Output], answers: dict, variants: dict) -> dict:
    """Keep only variant outputs that differ from the answer by more than the tolerance."""
    out = {}
    for vname, alt in variants.items():
        keep = {}
        for o in outputs:
            if o.name not in alt:
                continue
            a, w = alt[o.name], answers[o.name]
            if isinstance(w, str):
                if a != w:
                    keep[o.name] = a
            elif abs(a - w) > o.tolerance.allowance(w, o.unit):
                keep[o.name] = a
        if keep:
            out[vname] = keep
    return out


def _rand_date(rng: random.Random, y0: int = 2021, y1: int = 2034) -> date:
    return date(y0, 1, 1) + timedelta(days=rng.randrange((date(y1, 12, 31) - date(y0, 1, 1)).days))


# ---------------------------------------------------------------- SOFR

SOFR_CAL = ql.UnitedStates(ql.UnitedStates.SOFR)


def _sofr_holidays(a: date, b: date) -> list[date]:
    return _ql_holidays(SOFR_CAL, a, b)


def _sofr_path(rng: random.Random, days: list[date]) -> dict[date, float]:
    """Realistic daily SOFR prints in percent (2 dp), with drift and month-end spikes."""
    level = round(rng.uniform(0.3, 5.4), 2)
    out = {}
    for i, d in enumerate(days):
        if i and rng.random() < 0.3:
            level = round(min(max(level + rng.choice([-2, -1, -1, 1, 1, 2]) / 100, 0.01), 6.0), 2)
        spike = 0.0
        nxt = d + timedelta(days=1)
        while nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        if nxt.month != d.month and rng.random() < 0.7:  # month-end repo pressure
            spike = rng.choice([1, 2, 3, 5, 8]) / 100
        out[d] = round(level + spike, 2)
    return out


def sofr_compound(start: date, end: date, fixings: dict[date, float], hols: set[date],
                  lookback: int = 0, shift: bool = False, *, weighted: bool = True,
                  compounded: bool = True, basis: int = 360) -> float:
    """SOFR compounded in arrears over [start, end), in percent per annum.

    lookback without shift: interest-period days weight the fixing `lookback` business days
    earlier; observation shift: the whole observation period moves back `lookback` business days
    and its own day weights and length are used.
    """
    if shift:
        o_start, o_end = _add_bd(start, -lookback, hols), _add_bd(end, -lookback, hols)
        obs = [(b, b, (_add_bd(b, 1, hols) - b).days) for b in _bdays(o_start, o_end, hols)]
        days = (o_end - o_start).days
    else:
        obs = [(b, _add_bd(b, -lookback, hols), (_add_bd(b, 1, hols) - b).days)
               for b in _bdays(start, end, hols)]
        days = (end - start).days
    if not weighted:
        obs = [(b, f, 1) for b, f, _ in obs]
        days = len(obs)
    if compounded:
        prod = 1.0
        for _, f, n in obs:
            prod *= 1 + fixings[f] / 100 * n / basis
        return (prod - 1) * basis / days * 100
    return sum(fixings[f] * n for _, f, n in obs) / sum(n for _, _, n in obs)


def _ql_sofr_coupon(start: date, end: date, fixings: dict[date, float], hols, notional: float,
                    lookback: int, shift: bool) -> tuple[float, float]:
    cal = _bespoke(hols, f"SOFRX-{start}-{end}-{lookback}-{shift}")
    idx = ql.OvernightIndex(f"SOFRX{start.toordinal()}{lookback}{int(shift)}", 0, ql.USDCurrency(),
                            cal, ql.Actual360())
    for d, r in fixings.items():
        idx.addFixing(_qd(d), r / 100, True)
    with _EvalDate(end + timedelta(days=5)):
        cpn = ql.OvernightIndexedCoupon(_qd(end), notional, _qd(start), _qd(end), idx, 1.0, 0.0,
                                        ql.Date(), ql.Date(), ql.Actual360(), False,
                                        ql.RateAveraging.Compound, lookback, 0, shift)
        return cpn.rate() * 100, cpn.amount()


def _sofr_period(rng: random.Random, months: int) -> tuple[date, date, list[date]]:
    """A start date a few weeks before a US government-securities holiday, and its end date."""
    while True:
        anchor = _rand_date(rng, 2021, 2034)
        hols_near = _sofr_holidays(anchor, anchor + timedelta(days=400))
        if hols_near:
            break
    h = rng.choice(hols_near[:6])
    hols = set(_sofr_holidays(h - timedelta(days=200), h + timedelta(days=200)))
    start = _roll_fwd(h - timedelta(days=rng.randint(3, 25 * months)), hols)
    end = _roll_fwd(_add_months(start, months), hols)
    return start, end, sorted(hols)


def _sofr_market(fix: dict[date, float], hols: list[date], a: date, b: date) -> dict:
    return {
        "sofr_fixings_pct": {_iso(d): r for d, r in sorted(fix.items())},
        "fixings_note": ("SOFR in percent, keyed by the business day it applies to (its value "
                         "date; it is published the next business day)."),
        "us_government_securities_holidays": [_iso(h) for h in hols if a <= h <= b],
        "business_days": ("weekdays that are not in us_government_securities_holidays"),
    }


RATE_TOL = Tolerance("bp", 0.05)
MONEY_TOL = Tolerance("relative", 1e-5)


def _build_sofr_compound(rng: random.Random, iid: str) -> Instance:
    months = rng.choice([1, 1, 3, 3, 6])
    start, end, hols = _sofr_period(rng, months)
    hs = set(hols)
    days = _bdays(start, end, hs)
    fix = _sofr_path(rng, days)
    notional = rng.choice([5, 10, 25, 50, 100, 250]) * 1_000_000
    outputs = [
        Output("compounded_rate", "%", RATE_TOL,
               "SOFR compounded in arrears over the interest period, % p.a. (ACT/360)"),
        Output("interest_amount", "USD", MONEY_TOL, "interest on the notional for the period"),
    ]
    acc = (end - start).days / 360
    rate = sofr_compound(start, end, fix, hs)
    answers = {"compounded_rate": rate, "interest_amount": notional * rate / 100 * acc}
    q_rate, q_amt = _ql_sofr_coupon(start, end, fix, hols, notional, 0, False)
    check = {"compounded_rate": q_rate, "interest_amount": q_amt}

    def var(r, basis=360):
        return {"compounded_rate": r, "interest_amount": notional * r / 100 * (end - start).days / basis}

    variants = _prune(outputs, answers, {
        "simple-not-compounded": var(sofr_compound(start, end, fix, hs, compounded=False)),
        "unweighted-weekends": var(sofr_compound(start, end, fix, hs, weighted=False)),
        "daycount-act-365": var(sofr_compound(start, end, fix, hs, basis=365), 365),
    })
    return Instance(
        iid, AREA, 2, "rates-fx.sofr-compound",
        instrument={
            "type": "floating-rate loan interest period",
            "index": "SOFR compounded in arrears (no lookback, no lockout, no observation shift)",
            "notional_usd": notional,
            "accrual_start": _iso(start),
            "accrual_end": _iso(end),
            "day_count": "ACT/360",
            "spread_bp": 0,
            "compounding": ("daily: each business day's SOFR applies for the calendar days until "
                            "the next business day"),
        },
        market=_sofr_market(fix, hols, start - timedelta(days=7), end + timedelta(days=7)),
        question=(f"Compute SOFR compounded in arrears for the interest period {_iso(start)} to "
                  f"{_iso(end)} (start inclusive, end exclusive) as an annualised ACT/360 rate "
                  "(compounded_rate, in percent, unrounded), and the interest on the notional for "
                  "the period (interest_amount, USD)."),
        outputs=outputs, answers=answers, check=check, variants=variants,
        sources=["answers: daily compounding loop in rates_fx.sofr_compound",
                 "check: QuantLib OvernightIndexedCoupon on a bespoke calendar with the fixings"],
    )


def _build_sofr_lookback(rng: random.Random, iid: str) -> Instance:
    months = rng.choice([1, 3, 3, 6])
    start, end, hols = _sofr_period(rng, months)
    hs = set(hols)
    lookback = rng.choice([2, 2, 5, 5])
    shift = rng.random() < 0.5
    days = _bdays(_add_bd(start, -lookback - 3, hs), end, hs)
    fix = _sofr_path(rng, days)
    notional = rng.choice([10, 25, 50, 100, 200]) * 1_000_000
    acc = (end - start).days / 360
    method = "observation shift" if shift else "lookback without observation shift"
    outputs = [
        Output("compounded_rate", "%", RATE_TOL, "the compounded SOFR rate for the period, % p.a."),
        Output("interest_amount", "USD", MONEY_TOL, "interest payable for the interest period"),
    ]
    rate = sofr_compound(start, end, fix, hs, lookback, shift)
    answers = {"compounded_rate": rate, "interest_amount": notional * rate / 100 * acc}
    q_rate, q_amt = _ql_sofr_coupon(start, end, fix, hols, notional, lookback, shift)
    check = {"compounded_rate": q_rate, "interest_amount": q_amt}

    def var(r):
        return {"compounded_rate": r, "interest_amount": notional * r / 100 * acc}

    variants = _prune(outputs, answers, {
        "no-lookback": var(sofr_compound(start, end, fix, hs)),
        ("lookback-without-shift" if shift else "observation-shift"):
            var(sofr_compound(start, end, fix, hs, lookback, not shift)),
        "simple-not-compounded": var(sofr_compound(start, end, fix, hs, lookback, shift,
                                                   compounded=False)),
        "unweighted-weekends": var(sofr_compound(start, end, fix, hs, lookback, shift,
                                                 weighted=False)),
    })
    return Instance(
        iid, AREA, 3, "rates-fx.sofr-lookback",
        instrument={
            "type": "SOFR floating-rate loan interest period",
            "index": "SOFR compounded in arrears",
            "method": f"{method}, {lookback} US government securities business days",
            "lockout_days": 0,
            "notional_usd": notional,
            "accrual_start": _iso(start),
            "accrual_end": _iso(end),
            "day_count": "ACT/360",
            "spread_bp": 0,
        },
        market=_sofr_market(fix, hols, min(fix) - timedelta(days=7), end + timedelta(days=7)),
        question=(f"The loan pays SOFR compounded in arrears with a {lookback}-day {method}. "
                  f"For the interest period {_iso(start)} to {_iso(end)}, compute the compounded "
                  "rate (compounded_rate, % p.a., unrounded) and the interest payable "
                  "(interest_amount, USD) under market-standard conventions."),
        outputs=outputs, answers=answers, check=check, variants=variants,
        sources=["answers: daily compounding loop in rates_fx.sofr_compound",
                 "check: QuantLib OvernightIndexedCoupon(lookbackDays, applyObservationShift)"],
    )


def sofr_average(pub: date, n: int, fixings: dict[date, float], hols: set[date], *,
                 weighted: bool = True, compounded: bool = True, basis: int = 360) -> float:
    """NY Fed n-day SOFR Average published on `pub`, in percent (unrounded).

    Calculation period: the n calendar days [pub - n, pub). Each business day's SOFR applies
    until the next business day; when pub - n is not a business day, the SOFR of the preceding
    business day applies from pub - n to the first business day.
    """
    a = pub - timedelta(days=n)
    first = _roll_fwd(a, hols)
    runs = []
    if first > a:  # the start is not a business day: the preceding business day's SOFR applies
        runs.append((_add_bd(a, -1, hols), (first - a).days))
    for b in _bdays(first, pub, hols):
        runs.append((b, (min(_add_bd(b, 1, hols), pub) - b).days))
    if not weighted:
        runs = [(b, 1) for b, _ in runs]
    dc = sum(k for _, k in runs)
    if not compounded:
        return sum(fixings[b] * k for b, k in runs) / dc
    prod = 1.0
    for b, k in runs:
        prod *= 1 + fixings[b] / 100 * k / basis
    return (prod - 1) * basis / dc * 100


def _sofr_average_fractions(pub: date, n: int, fixings: dict[date, float], hols: set[date]) -> float:
    """Second method: assign each calendar day its rate, group equal runs, exact fractions."""
    days = [pub - timedelta(days=k) for k in range(n, 0, -1)]

    def source(d: date) -> date:
        while not _is_bd(d, hols):
            d -= timedelta(days=1)
        return d

    prod = Fraction(1)
    for src, grp in groupby(days, key=source):
        k = len(list(grp))
        prod *= 1 + Fraction(str(fixings[src])) / 100 * k / 360
    return float((prod - 1) * Fraction(360, n) * 100)


def _build_sofr_averages(rng: random.Random, iid: str) -> Instance:
    while True:
        h = rng.choice(_sofr_holidays(_rand_date(rng), _rand_date(rng, 2035, 2035)) or [None])
        if h:
            break
    hols = sorted(_sofr_holidays(h - timedelta(days=250), h + timedelta(days=60)))
    hs = set(hols)
    # a publication date shortly after a holiday, or one whose 30- or 90-day start is a holiday
    pub = _roll_fwd(h + timedelta(days=rng.choice([1, 2, 3, 30, 31, 90, 91])), hs)
    days = _bdays(_add_bd(pub - timedelta(days=90), -3, hs), pub, hs)
    fix = _sofr_path(rng, days)
    tol = Tolerance("bp", 0.05)
    outputs = [Output("sofr_30d_average", "%", tol, "30-day SOFR Average published on the date"),
               Output("sofr_90d_average", "%", tol, "90-day SOFR Average published on the date")]
    answers = {"sofr_30d_average": sofr_average(pub, 30, fix, hs),
               "sofr_90d_average": sofr_average(pub, 90, fix, hs)}
    check = {"sofr_30d_average": _sofr_average_fractions(pub, 30, fix, hs),
             "sofr_90d_average": _sofr_average_fractions(pub, 90, fix, hs)}

    def var(**kw):
        return {"sofr_30d_average": sofr_average(pub, 30, fix, hs, **kw),
                "sofr_90d_average": sofr_average(pub, 90, fix, hs, **kw)}

    variants = _prune(outputs, answers, {
        "simple-not-compounded": var(compounded=False),
        "unweighted-weekends": var(weighted=False),
    })
    return Instance(
        iid, AREA, 2, "rates-fx.sofr-averages",
        instrument={
            "type": "SOFR Averages (Federal Reserve Bank of New York)",
            "publication_date": _iso(pub),
            "definition": (
                "The n-day SOFR Average published on date P compounds SOFR over the n calendar "
                "days from P - n (inclusive) to P (exclusive): average = [prod(1 + SOFR_i * n_i "
                "/ 360) - 1] * 360 / n, where SOFR_i is the SOFR for business day i in the "
                "period, n_i the calendar days it applies for (until the next business day or "
                "P). If P - n is not a business day, the SOFR of the business day before P - n "
                "applies from P - n until the first business day in the period."),
        },
        market=_sofr_market(fix, hols, min(fix) - timedelta(days=7), pub + timedelta(days=7)),
        question=(f"Compute the 30-day and 90-day SOFR Averages published on {_iso(pub)} "
                  "(sofr_30d_average and sofr_90d_average, in percent, to at least 5 decimal "
                  "places)."),
        outputs=outputs, answers=answers, check=check, variants=variants,
        sources=["answers: business-day loop in rates_fx.sofr_average",
                 "check: calendar-day runs grouped by applicable fixing, exact fractions"],
    )


# ---------------------------------------------------------------- curve bootstrap

def bootstrap(instruments: list[tuple[float, list[tuple[float, float]]]]) -> list[tuple[float, float]]:
    """Discount-factor pillars from instruments [(price, [(t, cash flow), ...]), ...] in order.

    Each instrument adds a pillar at its last cash-flow time; cash flows between the previous
    pillar and the new one use log-linear interpolation of discount factors, so the new pillar
    is solved by bisection on the pricing equation.
    """
    pillars = [(0.0, 1.0)]

    def df_at(t: float, pts) -> float:
        for (t0, d0), (t1, d1) in pairwise(pts):
            if t0 <= t <= t1:
                w = (t - t0) / (t1 - t0)
                return math.exp((1 - w) * math.log(d0) + w * math.log(d1))
        raise ValueError(f"t={t} outside the curve")

    for price, flows in instruments:
        t_n = flows[-1][0]

        def pv(df_n: float, t_n=t_n, flows=flows) -> float:
            pts = [*pillars, (t_n, df_n)]
            return sum(cf * df_at(t, pts) for t, cf in flows)

        lo, hi = 1e-6, 2.0
        for _ in range(200):
            mid = (lo + hi) / 2
            if pv(mid) > price:
                hi = mid
            else:
                lo = mid
        pillars.append((t_n, (lo + hi) / 2))
    return pillars


def _loglinear(pillars, t: float) -> float:
    for (t0, d0), (t1, d1) in pairwise(pillars):
        if t0 <= t <= t1:
            w = (t - t0) / (t1 - t0)
            return d0 ** (1 - w) * d1 ** w
    raise ValueError(t)


def _linear_zero(pillars, t: float) -> float:
    zs = [(tt, -math.log(d) / tt) for tt, d in pillars[1:]]
    if t <= zs[0][0]:
        return math.exp(-zs[0][1] * t)
    for (t0, z0), (t1, z1) in pairwise(zs):
        if t0 <= t <= t1:
            z = z0 + (z1 - z0) * (t - t0) / (t1 - t0)
            return math.exp(-z * t)
    raise ValueError(t)


def _build_curve_bootstrap(rng: random.Random, iid: str) -> Instance:
    ref = _rand_date(rng, 2022, 2033)
    while ref.weekday() >= 5:
        ref += timedelta(days=1)
    dep_m = [1, 3, 6]
    swp_y = [1, 2, 3, 4, 5][: rng.choice([3, 4, 5])]
    lvl = rng.uniform(0.8, 5.0)
    slope = rng.uniform(-0.35, 0.35)
    dep_r = {m: round(lvl + slope * m / 12 + rng.uniform(-0.03, 0.03), 4) for m in dep_m}
    swp_r = {y: round(lvl + slope * y + rng.uniform(-0.04, 0.04), 4) for y in swp_y}
    last = _add_months(ref, 12 * swp_y[-1])
    t1 = ref + timedelta(days=rng.randint(45, (last - ref).days - 100))
    t2 = _add_months(t1, 3)

    def yf(a, b, basis):
        return (b - a).days / basis

    def build(dep_basis=360):
        ins = []
        for m in dep_m:
            mat = _add_months(ref, m)
            ins.append((1.0, [(yf(ref, mat, 365), 1 + dep_r[m] / 100 * yf(ref, mat, dep_basis))]))
        for y in swp_y:
            dates = [_add_months(ref, 12 * k) for k in range(y + 1)]
            flows = [(yf(ref, b, 365), swp_r[y] / 100 * yf(a, b, 360))
                     for a, b in pairwise(dates)]
            flows[-1] = (flows[-1][0], flows[-1][1] + 1)
            ins.append((1.0, flows))
        return bootstrap(ins)

    def outs(pillars, interp=_loglinear, zero_basis=365, fwd_basis=360):
        d1 = interp(pillars, yf(ref, t1, 365))
        d2 = interp(pillars, yf(ref, t2, 365))
        return {"discount_factor": d1,
                "zero_rate": -math.log(d1) / yf(ref, t1, zero_basis) * 100,
                "forward_rate": (d1 / d2 - 1) / yf(t1, t2, fwd_basis) * 100}

    pillars = build()
    answers = outs(pillars)
    # check: QuantLib PiecewiseLogLinearDiscount from deposit and par-bond helpers
    with _EvalDate(ref):
        helpers = [ql.DepositRateHelper(dep_r[m] / 100, ql.Period(m, ql.Months), 0,
                                        ql.NullCalendar(), ql.Unadjusted, False, ql.Actual360())
                   for m in dep_m]
        for y in swp_y:
            sched = ql.Schedule(ql.DateVector([_qd(_add_months(ref, 12 * k)) for k in range(y + 1)]))
            helpers.append(ql.FixedRateBondHelper(ql.QuoteHandle(ql.SimpleQuote(100.0)), 0, 100.0,
                                                  sched, [swp_r[y] / 100], ql.Actual360(),
                                                  ql.Unadjusted, 100.0, _qd(ref)))
        curve = ql.PiecewiseLogLinearDiscount(_qd(ref), helpers, ql.Actual365Fixed())
        check = {
            "discount_factor": curve.discount(_qd(t1)),
            "zero_rate": curve.zeroRate(_qd(t1), ql.Actual365Fixed(), ql.Continuous).rate() * 100,
            "forward_rate": curve.forwardRate(_qd(t1), _qd(t2), ql.Actual360(),
                                              ql.Simple).rate() * 100,
        }
    outputs = [
        Output("discount_factor", "per 1", Tolerance("absolute", 2e-6),
               f"discount factor from {_iso(ref)} to {_iso(t1)}"),
        Output("zero_rate", "%", Tolerance("bp", 0.1),
               f"continuously compounded ACT/365F zero rate to {_iso(t1)}"),
        Output("forward_rate", "%", Tolerance("bp", 0.1),
               f"simple ACT/360 forward rate from {_iso(t1)} to {_iso(t2)}"),
    ]
    variants = _prune(outputs, answers, {
        "linear-zero-interp": outs(pillars, _linear_zero),
        "deposit-act-365": outs(build(365)),
        "zero-act-360-time": outs(pillars, zero_basis=360),
        "forward-act-365": outs(pillars, fwd_basis=365),
    })
    return Instance(
        iid, AREA, 2, "rates-fx.curve-bootstrap",
        instrument={
            "type": "USD discount curve",
            "curve_date": _iso(ref),
            "deposits": [{"tenor": f"{m}M", "maturity": _iso(_add_months(ref, m)),
                          "rate_pct": dep_r[m], "day_count": "ACT/360", "compounding": "simple"}
                         for m in dep_m],
            "par_swaps": [{"tenor": f"{y}Y", "maturity": _iso(_add_months(ref, 12 * y)),
                           "fixed_rate_pct": swp_r[y], "fixed_leg": "annual, ACT/360",
                           "fixed_payment_dates": [_iso(_add_months(ref, 12 * k))
                                                   for k in range(1, y + 1)]}
                          for y in swp_y],
            "rules": ("All instruments start on the curve date (no spot lag); dates are "
                      "unadjusted. Each par swap prices at par: sum(rate * accrual_i * DF_i) + "
                      "DF_n = 1 (equivalently a par bond). Interpolate discount factors "
                      "log-linearly in time t = days/365 from the curve date."),
        },
        market={"quotes_as_of": _iso(ref)},
        question=(f"Bootstrap discount factors from the deposits and par swaps, then give the "
                  f"discount factor to {_iso(t1)} (discount_factor), the continuously compounded "
                  f"zero rate to that date on ACT/365F (zero_rate, %), and the simple ACT/360 "
                  f"forward rate from {_iso(t1)} to {_iso(t2)} (forward_rate, %)."),
        outputs=outputs, answers=answers, check=check, variants=variants,
        sources=["answers: rates_fx.bootstrap (bisection per pillar) + log-linear DF interp",
                 ("check: QuantLib PiecewiseLogLinearDiscount with DepositRateHelper and "
                  "FixedRateBondHelper at par")],
    )


# ---------------------------------------------------------------- FX

# currency: (quoted against USD as CCYUSD?, typical USD-pair range, money-market day basis)
CCY = {
    "EUR": (True, (1.02, 1.20), 360),
    "GBP": (True, (1.20, 1.40), 365),
    "AUD": (True, (0.62, 0.75), 365),
    "NZD": (True, (0.56, 0.68), 365),
    "CAD": (False, (1.25, 1.42), 365),
    "CHF": (False, (0.78, 0.95), 360),
    "JPY": (False, (105.0, 160.0), 360),
}
PRIORITY = ["EUR", "GBP", "AUD", "NZD", "USD", "CAD", "CHF", "JPY"]
DEPO_RANGE = {"USD": (0.5, 5.5), "EUR": (0.0, 4.0), "GBP": (0.5, 5.5), "AUD": (1.0, 4.5),
              "NZD": (1.0, 5.5), "CAD": (0.5, 5.0), "CHF": (0.0, 1.5), "JPY": (-0.1, 1.0)}


def _pair(a: str, b: str) -> tuple[str, str]:
    """Market-standard (base, quote) order for two currencies."""
    return (a, b) if PRIORITY.index(a) < PRIORITY.index(b) else (b, a)


def _usd_pair(c: str) -> tuple[str, str]:
    return (c, "USD") if CCY[c][0] else ("USD", c)


def _pip(base: str, quote: str) -> float:
    return 0.01 if "JPY" in (base, quote) else 0.0001


def _dp(base: str, quote: str) -> int:
    return 3 if "JPY" in (base, quote) else 5


def _draw_usd_mid(rng: random.Random, c: str) -> float:
    lo, hi = CCY[c][1]
    b, q = _usd_pair(c)
    return round(rng.uniform(lo, hi), _dp(b, q))


def _name(b: str, q: str) -> str:
    return f"{b}/{q}"


def cross_mid(base: str, quote: str, quotes: dict[str, float]) -> float:
    """Cross from two USD pairs by the textbook case analysis."""
    pb, pq = _usd_pair(base), _usd_pair(quote)
    rb, rq = quotes[_name(*pb)], quotes[_name(*pq)]
    if pb[1] == "USD" and pq[0] == "USD":
        return rb * rq            # EUR/JPY = EUR/USD x USD/JPY
    if pb[1] == "USD" and pq[1] == "USD":
        return rb / rq            # EUR/GBP = EUR/USD / GBP/USD
    if pb[0] == "USD" and pq[0] == "USD":
        return rq / rb            # CAD/JPY = USD/JPY / USD/CAD
    raise ValueError(f"non-standard cross {base}/{quote}")


def _usd_value(c: str, quotes: dict[str, Fraction]) -> Fraction:
    """USD per one unit of c (exact)."""
    b, q = _usd_pair(c)
    r = quotes[_name(b, q)]
    return r if q == "USD" else 1 / r


def _build_fx_cross(rng: random.Random, iid: str) -> Instance:
    a, b = rng.sample(list(CCY), 2)
    base, quote = _pair(a, b)
    quotes = {_name(*_usd_pair(c)): _draw_usd_mid(rng, c) for c in (base, quote)}
    notional = rng.choice([1, 2, 5, 10, 25]) * 1_000_000
    pip = _pip(base, quote)
    cross = cross_mid(base, quote, quotes)
    answers = {"cross_rate": cross, "quote_amount": notional * cross}
    fq = {k: Fraction(str(v)) for k, v in quotes.items()}
    xc = _usd_value(base, fq) / _usd_value(quote, fq)
    check = {"cross_rate": float(xc), "quote_amount": float(xc * notional)}
    outputs = [Output("cross_rate", f"{quote} per {base}", Tolerance("absolute", pip / 10),
                      f"{base}/{quote} mid rate"),
               Output("quote_amount", quote, Tolerance("relative", 1e-5),
                      f"{quote} equivalent of the {base} notional at the cross mid")]
    pb, pq = _usd_pair(base), _usd_pair(quote)
    rb, rq = quotes[_name(*pb)], quotes[_name(*pq)]
    wrong = rb / rq if (pb[1] == "USD") != (pq[1] == "USD") else rb * rq
    variants = _prune(outputs, answers, {
        "inverted-cross": {"cross_rate": 1 / cross, "quote_amount": notional / cross},
        "wrong-combination": {"cross_rate": wrong, "quote_amount": notional * wrong},
    })
    return Instance(
        iid, AREA, 1, "rates-fx.fx-cross",
        instrument={"type": "FX cross rate", "pair": f"{base}/{quote}",
                    "quote_convention": f"{base}/{quote} = units of {quote} per 1 {base}",
                    "notional": {"currency": base, "amount": notional}},
        market={"mid_quotes": {k: v for k, v in quotes.items()},
                "quote_convention": "A/B is the number of B per 1 A"},
        question=(f"From the two USD mid quotes, compute the {base}/{quote} cross mid rate "
                  f"(cross_rate, {quote} per {base}, unrounded) and the {quote} amount equivalent "
                  f"to {notional} {base} at that rate (quote_amount)."),
        outputs=outputs, answers=answers, check=check, variants=variants,
        sources=["answers: case analysis multiply/divide in rates_fx.cross_mid",
                 "check: USD value of each currency as exact fractions, then their ratio"],
    )


def cross_bid_ask(base: str, quote: str, q: dict[str, tuple[float, float]]) -> tuple[float, float]:
    """Two-way cross from two-way USD quotes by the textbook rules."""
    pb, pq = _usd_pair(base), _usd_pair(quote)
    (bb, ba), (qb, qa) = q[_name(*pb)], q[_name(*pq)]
    if pb[1] == "USD" and pq[0] == "USD":       # EUR/JPY: multiply same sides
        return bb * qb, ba * qa
    if pb[1] == "USD" and pq[1] == "USD":       # EUR/GBP: divide opposite sides
        return bb / qa, ba / qb
    if pb[0] == "USD" and pq[0] == "USD":       # CAD/JPY = USD/JPY / USD/CAD, opposite sides
        return qb / ba, qa / bb
    raise ValueError("non-standard cross")


def _cross_bid_ask_usd_legs(base: str, quote: str,
                            q: dict[str, tuple[Fraction, Fraction]]) -> tuple[Fraction, Fraction]:
    """Second method: sell base for USD, then sell USD for quote, at the dealer's side."""
    def sell_for_usd(c):  # USD received per 1 c when the client sells c
        b, qq = _usd_pair(c)
        bid, ask = q[_name(b, qq)]
        return bid if qq == "USD" else 1 / ask

    def buy_with_usd(c):  # USD paid per 1 c when the client buys c
        b, qq = _usd_pair(c)
        bid, ask = q[_name(b, qq)]
        return ask if qq == "USD" else 1 / bid

    return sell_for_usd(base) / buy_with_usd(quote), buy_with_usd(base) / sell_for_usd(quote)


def _two_way(rng: random.Random, c: str) -> tuple[float, float]:
    mid = _draw_usd_mid(rng, c)
    b, q = _usd_pair(c)
    pip = _pip(b, q)
    half = rng.choice([0.5, 1, 1.5, 2, 3]) * pip
    dp = _dp(b, q)
    return round(mid - half, dp), round(mid + half, dp)


def _build_fx_cross_bidask(rng: random.Random, iid: str) -> Instance:
    a, b = rng.sample(list(CCY), 2)
    base, quote = _pair(a, b)
    q = {_name(*_usd_pair(c)): _two_way(rng, c) for c in (base, quote)}
    pip = _pip(base, quote)
    bid, ask = cross_bid_ask(base, quote, q)
    answers = {"cross_bid": bid, "cross_ask": ask, "spread_pips": (ask - bid) / pip}
    fq = {k: (Fraction(str(x)), Fraction(str(y))) for k, (x, y) in q.items()}
    cb, ca = _cross_bid_ask_usd_legs(base, quote, fq)
    check = {"cross_bid": float(cb), "cross_ask": float(ca), "spread_pips": float((ca - cb) / Fraction(str(pip)))}
    unit = f"{quote} per {base}"
    outputs = [Output("cross_bid", unit, Tolerance("absolute", pip / 10), f"{base}/{quote} bid"),
               Output("cross_ask", unit, Tolerance("absolute", pip / 10), f"{base}/{quote} ask"),
               Output("spread_pips", "pips", Tolerance("absolute", 0.1),
                      f"ask minus bid in {base}/{quote} pips ({pip} per pip)")]
    # wrong side: combine bid with bid and ask with ask whatever the structure
    pb, pq = _usd_pair(base), _usd_pair(quote)
    (bb, ba), (qb, qa) = q[_name(*pb)], q[_name(*pq)]
    mids = {k: (x + y) / 2 for k, (x, y) in q.items()}
    if pb[1] == "USD" and pq[1] == "USD":
        wb, wa = bb / qb, ba / qa
    elif pb[0] == "USD" and pq[0] == "USD":
        wb, wa = qb / bb, qa / ba
    else:
        wb, wa = ba * qa, bb * qb  # swapped sides on a multiply cross
    m = cross_mid(base, quote, mids)
    pipw = 0.0001 if "JPY" in (base, quote) else 0.01  # JPY pip slip
    variants = _prune(outputs, answers, {
        "wrong-side": {"cross_bid": wb, "cross_ask": wa, "spread_pips": (wa - wb) / pip},
        "inverted-cross": {"cross_bid": 1 / ask, "cross_ask": 1 / bid},
        "mid-for-both-sides": {"cross_bid": m, "cross_ask": m, "spread_pips": 0.0},
        "wrong-pip-size": {"spread_pips": (ask - bid) / pipw},
    })
    return Instance(
        iid, AREA, 2, "rates-fx.fx-cross-bidask",
        instrument={"type": "FX cross rate, two-way", "pair": f"{base}/{quote}",
                    "quote_convention": f"{base}/{quote} = units of {quote} per 1 {base}",
                    "pip_size": pip},
        market={"two_way_quotes": {k: {"bid": x, "ask": y} for k, (x, y) in q.items()},
                "quote_convention": "A/B bid/ask: the dealer buys/sells 1 A for B at bid/ask"},
        question=(f"A dealer quotes only the two USD pairs shown. Compute the {base}/{quote} "
                  f"cross bid and ask a client would get by dealing through USD on those quotes "
                  f"(cross_bid, cross_ask, unrounded) and the spread in {base}/{quote} pips "
                  f"(spread_pips)."),
        outputs=outputs, answers=answers, check=check, variants=variants,
        sources=["answers: textbook case rules in rates_fx.cross_bid_ask",
                 "check: sell-base-for-USD then buy-quote-with-USD legs in exact fractions"],
    )


# ---- spot value dates

FX_CAL = {
    "USD": ql.UnitedStates(ql.UnitedStates.FederalReserve),
    "EUR": ql.TARGET(),
    "GBP": ql.UnitedKingdom(ql.UnitedKingdom.Settlement),
    "JPY": ql.Japan(),
    "CAD": ql.Canada(ql.Canada.Settlement),
    "CHF": ql.Switzerland(),
    "AUD": ql.Australia(),
    "NZD": ql.NewZealand(),
}


def spot_date(base: str, quote: str, trade: date, hols: dict[str, set[date]], *,
              cad_t1: bool = True, usd_counts_t1: bool = False, usd_final: bool = True) -> date:
    """FX spot value date by market convention (see module docstring)."""
    ccys = [c for c in (base, quote) if c != "USD"]
    final = set().union(*(hols[c] for c in (base, quote)))
    if usd_final:
        final |= hols["USD"]
    if cad_t1 and {base, quote} == {"USD", "CAD"}:
        return _add_bd(trade, 1, hols["USD"] | hols["CAD"])
    count = [hols[c] | (hols["USD"] if usd_counts_t1 else set()) for c in ccys]
    d = max(_add_bd(trade, 2, h) for h in count)
    return _roll_fwd(d, final)


def _ql_spot_date(base: str, quote: str, trade: date, hols: dict[str, list[date]]) -> date:
    """Second method: scan candidate dates with QuantLib bespoke + joint calendars."""
    cals = {c: _bespoke(h, f"FX{c}{trade}") for c, h in hols.items()}
    t = _qd(trade)
    if {base, quote} == {"USD", "CAD"}:
        joint = ql.JointCalendar(cals["USD"], cals["CAD"])
        need, count_cals = 1, [joint]
    else:
        need, count_cals = 2, [cals[c] for c in (base, quote) if c != "USD"]
    final = ql.JointCalendar(cals[base], cals[quote], cals["USD"])
    d = t + 1
    while True:
        if all(c.businessDaysBetween(t, d, False, True) >= need for c in count_cals) \
                and final.isBusinessDay(d):
            return _pd(d)
        d += 1


def _build_fx_spot_date(rng: random.Random, iid: str) -> Instance:
    pairs = [_usd_pair(c) for c in CCY] + [("USD", "CAD")] * 2 + \
        [("EUR", "JPY"), ("GBP", "JPY"), ("EUR", "GBP"), ("AUD", "JPY"), ("EUR", "CHF"),
         ("CAD", "JPY"), ("AUD", "NZD")]
    base, quote = rng.choice(pairs)
    involved = sorted({base, quote, "USD"})
    while True:
        cal_c = "USD" if rng.random() < 0.4 else rng.choice(involved)
        y = rng.randint(2022, 2033)
        hl = _ql_holidays(FX_CAL[cal_c], date(y, 1, 1), date(y, 12, 31))
        h = rng.choice(hl)
        trade = h - timedelta(days=rng.randint(1, 4))
        lo, hi = trade - timedelta(days=10), trade + timedelta(days=25)
        hols = {c: set(_ql_holidays(FX_CAL[c], lo, hi)) for c in involved}
        if _is_bd(trade, hols[base] | hols[quote]):
            break
    ans = spot_date(base, quote, trade, hols)
    chk = _ql_spot_date(base, quote, trade, {c: sorted(v) for c, v in hols.items()})
    outputs = [Output("spot_value_date", "date", Tolerance("absolute", 0.5),
                      "spot value date, YYYY-MM-DD")]
    answers, check = {"spot_value_date": _iso(ans)}, {"spot_value_date": _iso(chk)}
    variants = {
        "usd-holiday-counted-on-t1": spot_date(base, quote, trade, hols, usd_counts_t1=True),
        "ignore-usd-holiday": spot_date(base, quote, trade, hols, usd_final=False),
        "no-holiday-roll": spot_date(base, quote, trade, {c: set() for c in involved}),
    }
    if {base, quote} == {"USD", "CAD"}:
        variants["cad-t-plus-2"] = spot_date(base, quote, trade, hols, cad_t1=False)
    variants = _prune(outputs, answers, {k: {"spot_value_date": _iso(v)} for k, v in variants.items()})
    return Instance(
        iid, AREA, 3, "rates-fx.fx-spot-date",
        instrument={"type": "FX spot trade", "pair": f"{base}/{quote}", "trade_date": _iso(trade),
                    "trade_date_weekday": trade.strftime("%A"),
                    **({} if "USD" in (base, quote) else {
                        "settlement_note": ("a cross: the value date must also be a USD "
                                            "(New York) business day")})},
        market={"holidays": {c: [_iso(d) for d in sorted(hols[c])] for c in involved},
                "holidays_cover": f"{_iso(lo)} to {_iso(hi)}",
                "note": "Saturdays and Sundays are non-business days in every centre."},
        question=(f"A {base}/{quote} spot trade is done on {_iso(trade)}. Using the settlement "
                  "holiday calendars given and market-standard FX spot conventions, what is the "
                  "spot value date (spot_value_date)?"),
        outputs=outputs, answers=answers, check=check, variants=variants,
        sources=["answers: count-then-roll rule in rates_fx.spot_date",
                 "check: candidate scan with QuantLib BespokeCalendar + JointCalendar"],
    )


# ---- forwards

def fx_forward(spot: float, r_base: float, r_quote: float, days: int, b_base: int,
               b_quote: int) -> float:
    """Covered interest parity with simple money-market rates (percent)."""
    return spot * (1 + r_quote / 100 * days / b_quote) / (1 + r_base / 100 * days / b_base)


def _build_fx_forward(rng: random.Random, iid: str) -> Instance:
    pairs = [_usd_pair(c) for c in CCY] + [("EUR", "JPY"), ("GBP", "JPY"), ("EUR", "GBP"),
                                           ("AUD", "JPY"), ("EUR", "CHF"), ("GBP", "CHF")]
    base, quote = rng.choice(pairs)
    mids = {_name(*_usd_pair(c)): _draw_usd_mid(rng, c) for c in (base, quote) if c != "USD"}
    spot = mids[_name(base, quote)] if "USD" in (base, quote) else \
        round(cross_mid(base, quote, mids), _dp(base, quote))
    spot_d = _rand_date(rng, 2022, 2033)
    while spot_d.weekday() >= 5:
        spot_d += timedelta(days=1)
    tenor_m = rng.choice([1, 2, 3, 6, 9, 12])
    fwd_d = _add_months(spot_d, tenor_m)
    while fwd_d.weekday() >= 5:
        fwd_d += timedelta(days=1)
    days = (fwd_d - spot_d).days
    r = {c: round(rng.uniform(*DEPO_RANGE[c]), 3) for c in (base, quote)}
    bb, bq = (360 if base in ("USD", "EUR", "JPY", "CHF") else 365), \
        (360 if quote in ("USD", "EUR", "JPY", "CHF") else 365)
    pip = _pip(base, quote)
    fwd = fx_forward(spot, r[base], r[quote], days, bb, bq)
    answers = {"forward_outright": fwd, "forward_points": (fwd - spot) / pip}

    def ql_fwd(b_b, b_q):
        dcs = {360: ql.Actual360(), 365: ql.Actual365Fixed()}
        a, z = _qd(spot_d), _qd(fwd_d)
        df_b = ql.InterestRate(r[base] / 100, dcs[b_b], ql.Simple, ql.Annual).discountFactor(a, z)
        df_q = ql.InterestRate(r[quote] / 100, dcs[b_q], ql.Simple, ql.Annual).discountFactor(a, z)
        return spot * df_b / df_q

    f_ql = ql_fwd(bb, bq)
    check = {"forward_outright": f_ql, "forward_points": (f_ql - spot) / pip}

    def var(f):
        return {"forward_outright": f, "forward_points": (f - spot) / pip}

    cont = spot * math.exp((r[quote] / bq - r[base] / bb) / 100 * days)
    unit = f"{quote} per {base}"
    outputs = [Output("forward_outright", unit, Tolerance("absolute", pip / 10),
                      f"{base}/{quote} outright forward for the forward value date"),
               Output("forward_points", "pips", Tolerance("absolute", 0.1),
                      f"forward minus spot in pips ({pip} per pip), signed")]
    variants = _prune(outputs, answers, {
        "daycount-act-360-both": var(fx_forward(spot, r[base], r[quote], days, 360, 360)),
        "daycount-act-365-both": var(fx_forward(spot, r[base], r[quote], days, 365, 365)),
        "rates-swapped": var(fx_forward(spot, r[quote], r[base], days, bq, bb)),
        "continuous-not-simple": var(cont),
    })
    return Instance(
        iid, AREA, 3, "rates-fx.fx-forward",
        instrument={"type": "FX outright forward", "pair": f"{base}/{quote}",
                    "spot_value_date": _iso(spot_d), "forward_value_date": _iso(fwd_d),
                    "tenor": f"{tenor_m}M"},
        market={"spot_mid": spot,
                "deposit_rates_pct": {c: {"rate": r[c], "period": f"{_iso(spot_d)} to {_iso(fwd_d)}",
                                          "compounding": "simple"} for c in (base, quote)},
                "note": "money-market deposit rates in each currency's standard day count"},
        question=(f"Using covered interest parity with the deposit rates given, compute the "
                  f"{base}/{quote} outright forward for value {_iso(fwd_d)} (forward_outright, "
                  f"unrounded) and the forward points in pips (forward_points, signed)."),
        outputs=outputs, answers=answers, check=check, variants=variants,
        sources=["answers: covered interest parity closed form in rates_fx.fx_forward",
                 "check: ratio of QuantLib InterestRate simple discount factors"],
    )


# ---- messy quote table

def _fmt_pair(rng: random.Random, b: str, q: str) -> str:
    return rng.choice([f"{b}/{q}", f"{b}{q}", f"{b.lower()}{q.lower()}", f" {b}/{q} ",
                       f"{b}-{q}", f"{b} {q}".lower()])


def _norm_pair(s: str) -> str:
    s = "".join(ch for ch in s.upper() if ch.isalpha())
    return f"{s[:3]}/{s[3:]}"


def _hms(sec: float) -> str:
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"


def latest_mids(rows: list[dict], asof: float, max_age: float) -> dict[str, float]:
    """Mid of the latest FIRM quote per pair with asof - max_age <= time <= asof."""
    ok = [r for r in rows if r["status"].strip().upper() == "FIRM"
          and asof - max_age <= r["t"] <= asof]
    ok.sort(key=lambda r: r["t"])
    return {_norm_pair(r["pair"]): (r["bid"] + r["ask"]) / 2 for r in ok}


def _parse_csv(text: str) -> list[dict]:
    lines = [ln for ln in text.strip().splitlines() if ln.strip()]
    out = []
    for ln in lines[1:]:
        t, pair, bid, ask, status = [x.strip() for x in ln.split(",")]
        h, m, s = t.split(":")
        out.append({"t": int(h) * 3600 + int(m) * 60 + float(s), "pair": pair, "bid": float(bid),
                    "ask": float(ask), "status": status})
    return out


def _build_fx_quotes_messy(rng: random.Random, iid: str) -> Instance:
    a, b = rng.sample(list(CCY), 2)
    base, quote = _pair(a, b)
    max_age = rng.choice([30, 60])
    asof = rng.randint(8 * 3600, 17 * 3600) + rng.randint(0, 999) / 1000
    rows = []

    def row(t, p, mid, status):
        pb, pq = _usd_pair(p)
        dp, pip = _dp(pb, pq), _pip(pb, pq)
        half = rng.choice([0.5, 1, 1.5, 2]) * pip
        rows.append({"t": round(t, 3), "pair": _fmt_pair(rng, pb, pq), "bid": round(mid - half, dp),
                     "ask": round(mid + half, dp), "status": status, "dp": dp})

    for c in (base, quote):
        pb, pq = _usd_pair(c)
        pip = _pip(pb, pq)
        mid = _draw_usd_mid(rng, c)

        def off(pip=pip):
            return rng.choice([-1, 1]) * rng.randint(3, 40) * pip

        u = rng.uniform(1, max_age / 3)
        row(asof - u, c, mid, "FIRM")                                     # the one to use
        row(asof - u - rng.uniform(1, max_age / 2), c, mid + off(), "FIRM")  # older but valid
        row(asof - max_age - rng.uniform(5, 600), c, mid + off(), "FIRM")   # stale
        row(asof - rng.uniform(0, u * 0.9), c, mid + off(), "INDIC")       # newer, indicative
        row(asof + rng.uniform(1, 30), c, mid + off(), "FIRM")             # after the as-of
    for c in rng.sample([x for x in CCY if x not in (base, quote)], 2):   # distractors
        row(asof - rng.uniform(0, max_age), c, _draw_usd_mid(rng, c), "FIRM")
    rng.shuffle(rows)
    csv = "time_utc,pair,bid,ask,status\n" + "\n".join(
        f"{_hms(r['t'])},{r['pair']},{r['bid']:.{r['dp']}f},{r['ask']:.{r['dp']}f},{r['status']}"
        for r in rows)
    notional = rng.choice([1, 3, 5, 10, 20]) * 1_000_000
    parsed = _parse_csv(csv)
    mids = latest_mids(parsed, asof, max_age)
    cross = cross_mid(base, quote, mids)
    answers = {"cross_mid": cross, "quote_amount": cross * notional}

    # check: one pass keeping the best row per pair, exact fractions throughout
    best: dict[str, tuple[Fraction, Fraction]] = {}
    lines = csv.splitlines()[1:]
    asof_f = Fraction(str(asof)).limit_denominator(1000)
    for ln in lines:
        t, pair, bid, ask, status = (x.strip() for x in ln.split(","))
        h, m, s = t.split(":")
        tt = Fraction(int(h) * 3600 + int(m) * 60) + Fraction(s)
        key = "".join(ch for ch in pair.upper() if ch.isalpha())
        if status.upper() != "FIRM" or tt > asof_f or tt < asof_f - max_age:
            continue
        if key not in best or tt > best[key][0]:
            best[key] = (tt, (Fraction(bid) + Fraction(ask)) / 2)
    fq = {f"{k[:3]}/{k[3:]}": v for k, (_, v) in best.items()}
    xc = _usd_value(base, fq) / _usd_value(quote, fq)
    check = {"cross_mid": float(xc), "quote_amount": float(xc * notional)}

    pip = _pip(base, quote)
    outputs = [Output("cross_mid", f"{quote} per {base}", Tolerance("absolute", pip / 10),
                      f"{base}/{quote} mid from the cleaned quotes"),
               Output("quote_amount", quote, Tolerance("relative", 1e-5),
                      f"{quote} equivalent of {notional} {base} at cross_mid")]

    def var(m):
        x = cross_mid(base, quote, m)
        return {"cross_mid": x, "quote_amount": x * notional}

    def latest(pred):
        sel = sorted((r for r in parsed if pred(r)), key=lambda r: r["t"])
        return {_norm_pair(r["pair"]): (r["bid"] + r["ask"]) / 2 for r in sel}

    variants = _prune(outputs, answers, {
        "indicative-quote-used": var(latest(lambda r: asof - max_age <= r["t"] <= asof)),
        "future-quote-used": var(latest(lambda r: r["status"] == "FIRM" and r["t"] >= asof - max_age)),
        "stale-ignored-age-filter": var(latest(lambda r: r["status"] == "FIRM" and r["t"] <= asof)),
        "first-valid-not-latest": var({_norm_pair(r["pair"]): (r["bid"] + r["ask"]) / 2 for r in
                                       sorted(parsed, key=lambda r: -r["t"])
                                       if r["status"] == "FIRM" and asof - max_age <= r["t"] <= asof}),
    })
    return Instance(
        iid, AREA, 4, "rates-fx.fx-quotes-messy",
        instrument={"type": "FX cross conversion", "pair": f"{base}/{quote}",
                    "notional": {"currency": base, "amount": notional}},
        market={
            "as_of_time_utc": _hms(asof),
            "quotes_csv": csv,
            "cleaning_rules": [
                "pair names are written inconsistently; normalise them",
                "use only rows with status FIRM (INDIC rows are indicative)",
                "ignore rows timestamped after the as-of time",
                f"ignore stale rows: older than {max_age} seconds before the as-of time",
                "for each pair use the most recent remaining row; mid = (bid + ask) / 2",
                "rows for other pairs are irrelevant",
            ],
        },
        question=(f"Clean the dealer quote log as the rules say, then compute the {base}/{quote} "
                  f"cross mid from the two USD pairs (cross_mid, {quote} per {base}, unrounded) "
                  f"and the {quote} equivalent of {notional} {base} (quote_amount)."),
        outputs=outputs, answers=answers, check=check, variants=variants,
        sources=["answers: filter + sort + latest per pair, then rates_fx.cross_mid",
                 "check: single pass with exact fractions, USD-value ratio"],
    )


for _name_, _lvl, _build, _desc in [
    ("sofr-compound", 2, _build_sofr_compound, "SOFR compounded in arrears and interest"),
    ("sofr-lookback", 3, _build_sofr_lookback, "SOFR with lookback or observation shift"),
    ("sofr-averages", 2, _build_sofr_averages, "NY Fed 30- and 90-day SOFR Averages"),
    ("curve-bootstrap", 2, _build_curve_bootstrap, "deposit + par swap bootstrap, DF/zero/fwd"),
    ("fx-cross", 1, _build_fx_cross, "cross mid from two USD pairs"),
    ("fx-cross-bidask", 2, _build_fx_cross_bidask, "two-way cross rates and spread in pips"),
    ("fx-spot-date", 3, _build_fx_spot_date, "FX spot value date on holiday calendars"),
    ("fx-forward", 3, _build_fx_forward, "FX forward outright and points by CIP"),
    ("fx-quotes-messy", 4, _build_fx_quotes_messy, "cross mid from a messy quote log"),
]:
    register(Template(f"{AREA}.{_name_}", AREA, _lvl, _build, _desc))
