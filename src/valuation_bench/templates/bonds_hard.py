"""Hard bond templates (v0.2): market conventions are left for the model to know.

v0.1 tasks state their conventions and are single textbook calculations. These
describe the instrument the way the market does ("a 52-week US Treasury bill",
"a Treasury FRN", "regular settlement") and give only the data a practitioner
would have. What each template withholds:

- ``bonds.tbill-investment-rate-hard`` (3): the 31 CFR 356 Appendix B VI.D
  quadratic for bills over a half-year, the 366-day year when the year after
  the issue date holds 29 February, and the six-decimal auction price rounding.
- ``bonds.frn-payment-hard`` (3): the 13-week high rate's conversion to a
  money-market yield, the rate taking effect the calendar day after each
  auction, the zero floor on index + spread (per day), and the two-business-day
  lockout before the payment date. US holidays are not listed (none fall in
  the windows that matter; the auction dates already reflect them).
- ``bonds.tips-deflation-hard`` (3): the reference-CPI rule (3-month lag,
  daily interpolation), Appendix B rounding, that coupons and the adjusted
  principal use the actual (sub-1) index ratio before maturity, that only the
  principal at maturity is floored at par, and that the real yield ignores the
  ratio.
- ``bonds.callable-negative-ytw-hard`` (3): corporate day count and yield
  convention; that a yield to call can be deeply negative (no clamp).
- ``bonds.treasury-odd-coupon-hard`` (3): regular (T+1) settlement and the US
  holidays, act/act semiannual, the end-of-month coupon rule, and Treasury's
  short/long first-coupon accrual and pricing (31 CFR 356 Appendix B I).
- ``bonds.treasury-term-sheet-hard`` (4): everything, from a prose paragraph:
  schedule (end-of-month), day count, settlement, the 32nds quote.

Ground truth: valuation-service where it implements the rule correctly (T-bill
investment rate VS-202, FRN accrual VS-205, TIPS deflation VS-206, negative
yields VS-203, all verified against the live service on 17 Dec 2026); our own
CFR implementation otherwise, always checked by a different method (QuantLib,
exact fractions, or a different algorithm).
"""
from __future__ import annotations

import calendar
import math
import random
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction

import QuantLib as ql

from .. import fintekkers as fk
from ..core import Instance, Output, Template, register
from .bonds import (
    LAST_SETTLE,
    Bond,
    Redraw,
    ab,
    add_business_days,
    add_months,
    bp,
    frac_str,
    holiday_list,
    is_business,
    is_eom,
    iso,
    keep_distinct,
    np_busday,
    parse_32nds,
    parse_32nds_check,
    qd,
    ql_bond,
    ql_yield,
    rand_date,
    ref_cpi,
    retrying,
    round_half_up,
    to_32nds,
    us_holidays,
)

AREA = "bonds"
VS = fk.SERVICE


# SIFMA US bond market full-day closes, 2020-2028 (sifma.org holiday schedule, as checked in to
# valuation-service data/calendars/sifma_us_bond.csv v2026.1). Saturday holidays are not always moved
# to the Friday (e.g. Veterans Day 2023, New Year 2022) and Good Friday is a close only in some years,
# so dates where SIFMA and the federal calendar disagree are kept out of every settlement window.
SIFMA = frozenset(date.fromisoformat(d) for d in (
    "2020-01-01", "2020-01-20", "2020-02-17", "2020-04-10", "2020-05-25", "2020-07-03",
    "2020-09-07", "2020-10-12", "2020-11-11", "2020-11-26", "2020-12-25", "2021-01-01",
    "2021-01-18", "2021-02-15", "2021-05-31", "2021-07-05", "2021-09-06", "2021-10-11",
    "2021-11-11", "2021-11-25", "2021-12-24", "2022-01-17", "2022-02-21", "2022-04-15",
    "2022-05-30", "2022-06-20", "2022-07-04", "2022-09-05", "2022-10-10", "2022-11-11",
    "2022-11-24", "2022-12-26", "2023-01-02", "2023-01-16", "2023-02-20", "2023-05-29",
    "2023-06-19", "2023-07-04", "2023-09-04", "2023-10-09", "2023-11-23", "2023-12-25",
    "2024-01-01", "2024-01-15", "2024-02-19", "2024-03-29", "2024-05-27", "2024-06-19",
    "2024-07-04", "2024-09-02", "2024-10-14", "2024-11-11", "2024-11-28", "2024-12-25",
    "2025-01-01", "2025-01-20", "2025-02-17", "2025-04-18", "2025-05-26", "2025-06-19",
    "2025-07-04", "2025-09-01", "2025-10-13", "2025-11-11", "2025-11-27", "2025-12-25",
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-05-25", "2026-06-19", "2026-07-03",
    "2026-09-07", "2026-10-12", "2026-11-11", "2026-11-26", "2026-12-25", "2027-01-01",
    "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31", "2027-06-18", "2027-07-05",
    "2027-09-06", "2027-10-11", "2027-11-11", "2027-11-25", "2027-12-24", "2028-01-17",
    "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19", "2028-07-04", "2028-09-04",
    "2028-10-09", "2028-11-23", "2028-12-25",
))


def easter(y: int) -> date:
    """Gregorian Easter Sunday (anonymous Gregorian algorithm)."""
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(y, month, day + 1)


def bond_holidays(start: date, end: date) -> list[date]:
    if start.year < 2020 or end.year > 2028:
        raise Redraw("outside the SIFMA calendar held here")
    return sorted(h for h in SIFMA if start <= h <= end)


def ambiguous_days(start: date, end: date) -> set[date]:
    """Days that are a holiday on one of SIFMA / the federal calendar (+ Good Friday) but not both."""
    fed = set(holiday_list(start, end)) | {easter(y) - timedelta(2) for y in range(start.year, end.year + 1)}
    return {d for d in fed ^ set(bond_holidays(start, end)) if start <= d <= end}


def vs_value(req: dict) -> dict:
    """valuation-service reply, redrawing if it settled on another day (it rolls a holiday)."""
    reply = fk.value(req)
    if reply.get("settlement_date") not in (None, req["settlement"]):
        raise Redraw("valuation-service rolled the settlement date")
    return reply


# ================================================================== 1. T-bill investment rate (L3)

def year_days(issue: date) -> int:
    """366 when the year after the issue date contains 29 February (31 CFR 356 App. B VI.D)."""
    end = add_months(issue, 12)
    for y in range(issue.year, end.year + 1):
        if calendar.isleap(y) and issue < date(y, 2, 29) <= end:
            return 366
    return 365


def bill_price(d_pct: float, r: int) -> float:
    """Auction price per 100 from the discount rate, rounded to six decimals (half up)."""
    return round_half_up(100 - Fraction(str(d_pct)) * r / 360, 6)


def investment_rate(p: float, r: int, y: int) -> float:
    """Closed form: simple up to a half-year, else the CFR quadratic's positive root."""
    if 2 * r <= y:
        return (100 - p) / p * y / r
    a = r / (2 * y) - 0.25
    b = r / y
    c = (p - 100) / p
    return (-b + math.sqrt(b * b - 4 * a * c)) / (2 * a)


def investment_rate_bisect(p: float, r: int, y: int) -> float:
    """Check: bisection on the CFR price equation P[1+(r-y/2)i/y](1+i/2) = 100 in exact fractions."""
    P, R, Y = Fraction(str(p)), Fraction(r), Fraction(y)
    if 2 * R <= Y:
        def f(i):
            return P * (1 + i * R / Y) - 100
    else:
        def f(i):
            return P * (1 + (R - Y / 2) * i / Y) * (1 + i / 2) - 100
    lo, hi = Fraction(0), Fraction(1, 2)
    for _ in range(60):
        mid = (lo + hi) / 2
        if f(mid) > 0:
            hi = mid
        else:
            lo = mid
    return float((lo + hi) / 2)


def build_tbill_hard(rng: random.Random, iid: str) -> Instance:
    # 52-week bills issue on Thursdays; three draws in four issue inside a 29-February window
    if rng.random() < 0.75:
        lo, hi = rng.choice([(date(2023, 3, 2), date(2024, 2, 22)), (date(2027, 3, 4), date(2028, 2, 24))])
    else:
        lo, hi = rng.choice([(date(2024, 3, 7), date(2025, 2, 27)), (date(2025, 3, 6), date(2027, 2, 25)),
                             (date(2028, 3, 2), date(2028, 11, 30))])
    issue = rand_date(rng, lo, hi)
    issue -= timedelta((issue.weekday() - 3) % 7)
    maturity = issue + timedelta(weeks=52)
    hs = set(us_holidays(issue.year)) | set(us_holidays(maturity.year))
    if issue in hs or maturity in hs or issue < lo:
        raise Redraw("bill dates on a holiday")
    r = (maturity - issue).days
    y = year_days(issue)
    d_pct = round(rng.uniform(3.2, 5.4) / 0.005) * 0.005
    d_pct = round(d_pct, 3)
    price = bill_price(d_pct, r)
    auction = issue - timedelta(2)  # 52-week bills auction on the Tuesday before issue
    from_price = rng.random() < 0.4
    vs = vs_value({"product_type": "TBILL", "issue_date": iso(issue), "maturity_date": iso(maturity),
                   "settlement": iso(issue), "clean_price": price, "face": 1_000_000,
                   "measures": ["BOND_EQUIVALENT_YIELD"]})
    outputs = []
    if not from_price:
        outputs.append(Output("price", "per 100 face", ab(0.000001),
                              "auction price per 100 face, as Treasury announces it"))
    outputs.append(Output("investment_rate", "%", bp(0.1),
                          "investment rate (coupon-equivalent yield) as Treasury announces it"))
    answers = {"investment_rate": fk.measure(vs, "BOND_EQUIVALENT_YIELD") * 100}
    check = {"investment_rate": investment_rate_bisect(price, r, y) * 100}
    exact_price = float((Decimal(100) - Decimal(str(d_pct)) * r / Decimal(360)).quantize(
        Decimal("0.000001"), rounding=ROUND_HALF_UP))
    if not from_price:
        answers["price"] = price
        check["price"] = exact_price

    def alt(rate, px=price):
        out = {"investment_rate": rate * 100}
        if not from_price:
            out["price"] = px
        return out
    p365 = round(100 - d_pct * r / 365, 6)
    variants = {
        "simple-not-quadratic": alt((100 - price) / price * y / r),
        "simple-365": alt((100 - price) / price * 365 / r),
        "year-365-always": alt(investment_rate(price, r, 365)),
        "year-366-always": alt(investment_rate(price, r, 366)),
        "money-market-360": alt((100 - price) / price * 360 / r),
        "discount-rate-as-yield": alt(d_pct / 100),
        "price-on-365-basis": alt(investment_rate(p365, r, y), px=p365),
    }
    instrument = {"type": "52-week US Treasury bill", "auction_date": iso(auction), "issue_date": iso(issue),
                  "maturity_date": iso(maturity)}
    if from_price:
        market = {"auction_result": {"high_rate_pct": d_pct, "price_per_100": f"{price:.6f}"}}
        q = ("From the auction result, compute the investment rate Treasury announces for this bill "
             "(investment_rate), for a purchase at the auction price settling on the issue date.")
    else:
        market = {"auction_result": {"high_rate_pct": d_pct}}
        q = ("The bill was auctioned at the given high (discount) rate. Compute the auction price per 100 "
             "face as Treasury announces it (price) and the investment rate Treasury announces "
             "(investment_rate), for settlement on the issue date.")
    return Instance(
        iid, AREA, 3, "bonds.tbill-investment-rate-hard", instrument=instrument, market=market,
        question=q, outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[(f"answers: {VS} BOND_EQUIVALENT_YIELD (31 CFR 356 App. B VI.D investment rate, 366-day "
                  "year from the issue date: VS-202); price: own six-decimal rounding of 100(1-dr/360)"),
                 ("check: bisection in exact fractions on P[1+(r-y/2)i/y](1+i/2)=100 (simple form when "
                  "r <= y/2); price recomputed in exact fractions")],
    )


# ================================================================== 2. Treasury FRN payment (L3)

def mmy(d_pct: float, t: int) -> float:
    d = d_pct / 100
    return 360 * d / (360 - d * t)


def frn_interest(start: date, end: date, upto: date, auctions, spread_pct: float, holidays, lag=1,
                 lockout=True, conv=mmy, floor=True) -> float:
    """Interest per 100 accrued day by day from `start` up to (not including) `upto` in the period
    paying on `end` (31 CFR 356 App. B C.3): each day takes the latest auction before it (`lag`
    days after), skipping auctions in the two business days before `end`, + spread, floored at 0,
    /360. `auctions`: (auction date, high rate %, bill issue, bill maturity), in date order."""
    lock = add_business_days(end, -2, set(holidays))
    tot, d = 0.0, start
    while d < upto:
        eff = [x for x in auctions if x[0] + timedelta(lag) <= d and not (lockout and lock <= x[0] < end)]
        a = eff[-1]
        r = conv(a[1], (a[3] - a[2]).days) + spread_pct / 100
        tot += (max(r, 0.0) if floor else r) / 360 * 100
        d += timedelta(1)
    return tot


def frn_period(rng: random.Random, low: bool) -> tuple[date, date]:
    """(period start, payment date) on the Jan/Apr/Jul/Oct month-end cycle. The low-rate regime
    sits in 2020-2021; the normal one in 2025-2028. Most draws pick a payment date whose lockout
    swallows an auction (a Tuesday or Wednesday payment date)."""
    years = (2020, 2021) if low else (2025, 2026, 2027, 2028)
    ends = [date(y, m, calendar.monthrange(y, m)[1]) for y in years for m in (1, 4, 7, 10)]
    ends = [e for e in ends if e <= date(2028, 10, 31) and e > date(2020, 4, 30)]
    if rng.random() < 0.8:
        ends = [e for e in ends if e.weekday() in (1, 2)] or ends
    end = rng.choice(ends)
    return add_months(end, -3, eom=True), end


def build_frn_hard(rng: random.Random, iid: str) -> Instance:
    low = rng.random() < 0.8  # low-rate draws are redrawn more often; this nets out near 35%
    start, end = frn_period(rng, low)
    hs = set(SIFMA)
    # weekly 13-week bill auctions: Monday (Tuesday if Monday is a holiday); bills issue Thursday
    auctions = []
    mon = start - timedelta(days=start.weekday()) - timedelta(weeks=2)
    # low regime: a negative spread, with the bill rate wandering around minus the spread
    spread = rng.uniform(-0.09, -0.02) if low else rng.uniform(-0.02, 0.25)
    spread = round(round(spread / 0.001) * 0.001, 3)
    rate = -spread + rng.uniform(-0.01, 0.02) if low else rng.uniform(3.0, 5.0)
    rate = round(rate / 0.005) * 0.005
    while mon < end:
        a = mon if mon not in hs else mon + timedelta(1)
        issue = mon + timedelta(3)
        step = rng.gauss(0, 0.008) if low else rng.gauss(0, 0.03)
        rate = max(0.0, round((rate + step) / 0.005) * 0.005)
        auctions.append((a, round(rate, 3), issue, issue + timedelta(91)))
        mon += timedelta(7)
    lock = add_business_days(end, -2, hs)

    def total(upto: date, **kw):
        return frn_interest(start, end, upto, auctions, spread, hs, **kw)

    # settlement: a business day well before the lockout, with no auction in the two business days
    # before it (Treasury would exclude such an auction from a settlement amount too)
    settle = rand_date(rng, start + timedelta(10), lock - timedelta(4))
    if not is_business(settle, hs) or settle > LAST_SETTLE:
        raise Redraw("settlement not a business day")
    if any(add_business_days(settle, -2, hs) <= a[0] < settle for a in auctions):
        raise Redraw("auction in the two business days before settlement")
    pay, ai = total(end), total(settle)
    if low and (total(end, floor=False) > pay - 1e-4 or pay < 0.002):
        raise Redraw("the floor must bind on some days, not all")
    if not low and not any(lock <= a[0] < end for a in auctions) and rng.random() < 0.7:
        raise Redraw("prefer periods whose lockout matters")
    face = rng.choice([1_000_000, 2_500_000, 5_000_000, 10_000_000, 25_000_000])

    # check: exact-fraction piecewise intervals; lockout start from numpy.busday_offset
    lock_np = np_busday(end, -2, sorted(hs), roll="backward")

    def check_total(upto: date) -> Fraction:
        live = [x for x in auctions if not (lock_np <= x[0] < end)]
        acc = Fraction(0)
        for i, (a, r, iss, mat) in enumerate(live):
            lo = a + timedelta(1)
            hi = live[i + 1][0] + timedelta(1) if i + 1 < len(live) else end
            dq = Fraction(str(r)) / 100
            rr = 360 * dq / (360 - dq * (mat - iss).days) + Fraction(str(spread)) / 100
            lo2, hi2 = max(lo, start), min(hi, upto)
            if hi2 > lo2:
                acc += max(rr, Fraction(0)) * (hi2 - lo2).days
        return acc / 360 * 100

    issue_frn = add_months(start, -3 * rng.randint(0, 4), eom=True)
    vs = vs_value({"product_type": "TREASURY_FRN", "frequency": 4, "issue_date": iso(issue_frn),
                   "maturity_date": iso(add_months(issue_frn, 24, eom=True)), "settlement": iso(settle),
                   "clean_price": 100.0, "face": face, "spread_bps": round(spread * 100, 6),
                   "fixings": [[iso(a), r, iso(i), iso(m)] for a, r, i, m in auctions],
                   "measures": ["ACCRUED_INTEREST"]})
    vs_ai = fk.measure(vs, "ACCRUED_INTEREST") / face * 100
    outputs = [
        Output("accrued_interest", "per 100 face", ab(0.00005), "accrued interest at settlement per 100 face"),
        Output("interest_payment", "per 100 face", ab(0.00005),
               "interest paid on the interest payment date per 100 face"),
        Output("interest_payment_amount", "USD", ab(0.01),
               "interest paid on the interest payment date on the face amount held"),
    ]
    answers = {"accrued_interest": vs_ai, "interest_payment": pay, "interest_payment_amount": pay * face / 100}
    cp = float(check_total(end))
    check = {"accrued_interest": float(check_total(settle)), "interest_payment": cp,
             "interest_payment_amount": cp * face / 100}

    def alt(**kw):
        p = total(end, **kw)
        return {"accrued_interest": total(settle, **kw), "interest_payment": p,
                "interest_payment_amount": p * face / 100}
    variants = {
        "rate-effective-on-auction-date": alt(lag=0),
        "no-lockout": alt(lockout=False),
        "no-zero-floor": alt(floor=False),
        "discount-rate-not-converted": alt(conv=lambda r, t: r / 100),
        "mmy-on-365": alt(conv=lambda r, t: 365 * (r / 100) / (360 - r / 100 * t)),
        "act-365": {"accrued_interest": ai * 360 / 365, "interest_payment": pay * 360 / 365,
                    "interest_payment_amount": pay * 360 / 365 * face / 100},
    }
    return Instance(
        iid, AREA, 3, "bonds.frn-payment-hard",
        instrument={"type": "US Treasury floating rate note (2-year)", "dated_date": iso(issue_frn),
                    "maturity_date": iso(add_months(issue_frn, 24, eom=True)), "spread_pct": spread,
                    "current_interest_period": {"from": iso(start), "interest_payment_date": iso(end)}},
        market={"settlement_date": iso(settle), "face_amount_usd": face,
                "thirteen_week_bill_auctions": [
                    {"auction_date": iso(a), "high_rate_pct": r, "bill_issue_date": iso(i),
                     "bill_maturity_date": iso(m)} for a, r, i, m in auctions]},
        question=("Using Treasury's rules for its floating rate notes, compute the accrued interest per 100 "
                  "face at the settlement date (accrued_interest), the interest Treasury pays per 100 face "
                  "on the interest payment date for the current period (interest_payment), and that "
                  "payment in dollars on the face amount held (interest_payment_amount)."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[(f"answers: {VS} ACCRUED_INTEREST (VS-205: rate from the day after the auction, daily zero "
                  "floor, payment lockout) for accrued_interest; own day-by-day accrual under 31 CFR 356 "
                  "App. B C.3 for the interest payment (the service has no interest-payment measure)"),
                 ("check: exact-fraction piecewise intervals per auction, auctions in the two business days "
                  "before payment (numpy.busday_offset) excluded")],
    )


# ================================================================== 3. TIPS under deflation (L3)

def tips_cpi_path(rng: random.Random, start: date, end: date, peak_month: date) -> dict:
    """CPI-U NSA: mild inflation up to `peak_month`, then a deflation spell."""
    cpi, level, mo = {}, rng.uniform(305.0, 330.0), start
    while mo <= end:
        cpi[(mo.year, mo.month)] = round(level, 3)
        drift = rng.gauss(0.0015, 0.001) if mo < peak_month else rng.gauss(-0.0045, 0.002)
        level *= 1 + drift
        mo = add_months(mo, 1)
    return cpi


def build_tips_hard(rng: random.Random, iid: str) -> Instance:
    dated = date(rng.choice([2025, 2026, 2027]), rng.choice([1, 7]), 15)
    term = rng.choice([5, 10])
    maturity = date(dated.year + term, dated.month, 15)
    coupon = round(rng.uniform(0.125, 2.375) * 8) / 8
    # settlement 2-11 months after the dated date, before the next-but-one coupon
    settle = rand_date(rng, add_months(dated, 2), add_months(dated, 11))
    hs = set(bond_holidays(settle - timedelta(10), settle + timedelta(10)))
    if not is_business(settle, hs) or settle > LAST_SETTLE:
        raise Redraw("settlement not a business day")
    b = Bond(coupon, maturity, settle, "act/act-icma")
    if b.settle == b.prev:
        raise Redraw("settles on a coupon date")
    nxt = b.next
    first_m = add_months(date(dated.year, dated.month, 1), -3)
    last_m = add_months(date(nxt.year, nxt.month, 1), -2)
    peak = add_months(date(dated.year, dated.month, 1), -rng.randint(1, 3))
    cpi = tips_cpi_path(rng, first_m, last_m, peak)
    base = round_half_up(Fraction(ref_cpi(dated, cpi)), 5)

    def ratio(d, lag=3, rounded=True, interp=True):
        if interp:
            rc = ref_cpi(d, cpi, lag=lag)
        else:
            m = add_months(date(d.year, d.month, 1), -lag)
            rc = cpi[(m.year, m.month)]
        if not rounded:
            return rc / ref_cpi(dated, cpi)
        return round_half_up(Fraction(str(round_half_up(Fraction(rc), 5))) / Fraction(str(base)), 5)
    ir_s, ir_n = ratio(settle), ratio(nxt)
    if not (ir_s < 0.9995 and ir_n < 0.9995):
        raise Redraw("needs deflation since the dated date")
    final_ratio = round(rng.uniform(0.955, 0.995), 5)
    face = rng.choice([1_000_000, 2_000_000, 5_000_000, 10_000_000])
    clean = round(rng.uniform(96.0, 103.0) * 32) / 32
    table = {f"{y:04d}-{m:02d}": v for (y, m), v in sorted(cpi.items())}
    vs = vs_value({"product_type": "TIPS", "coupon": coupon, "frequency": 2, "day_count": "ACT_ACT_ICMA",
                   "issue_date": iso(dated), "maturity_date": iso(maturity), "settlement": iso(settle),
                   "clean_price": clean, "face": face, "base_cpi": base,
                   "cpi": [[y, m, v] for (y, m), v in sorted(cpi.items())],
                   "measures": ["INDEX_RATIO", "ACCRUED_INTEREST", "YIELD_TO_MATURITY"]})
    if abs(fk.measure(vs, "INDEX_RATIO") - ir_s) > 6e-6:
        raise Redraw("valuation-service index ratio disagrees")

    half = coupon / 200
    answers = {
        "index_ratio": ir_s,
        "inflation_adjusted_principal": face * ir_s,
        "accrued_interest": fk.measure(vs, "ACCRUED_INTEREST"),
        "next_coupon_amount": face * half * ir_n,
        "principal_at_maturity": face * max(final_ratio, 1.0),
        "final_coupon_amount": face * half * final_ratio,
        "real_yield": fk.measure(vs, "YIELD_TO_MATURITY") * 100,
    }
    # check: QuantLib lagged linear CPI fixings with exact-fraction rounding; QuantLib accrual and yield
    ql.Settings.instance().evaluationDate = qd(settle)
    idx = ql.USCPI()
    idx.clearFixings()
    for (y, m), v in cpi.items():
        idx.addFixing(ql.Date(1, m, y), v)

    def q_ratio(d):
        ql.Settings.instance().evaluationDate = qd(d)
        rc = round_half_up(Fraction(ql.CPI.laggedFixing(idx, qd(d), ql.Period(3, ql.Months), ql.CPI.Linear)), 5)
        qb = round_half_up(Fraction(ql.CPI.laggedFixing(idx, qd(dated), ql.Period(3, ql.Months),
                                                         ql.CPI.Linear)), 5)
        return Fraction(str(round_half_up(Fraction(str(rc)) / Fraction(str(qb)), 5)))
    qs, qn = q_ratio(settle), q_ratio(nxt)
    idx.clearFixings()
    qbond = ql_bond(coupon, maturity, settle, "act/act-icma")
    F, H, R = Fraction(face), Fraction(str(coupon)) / 200, Fraction(str(final_ratio))
    check = {
        "index_ratio": float(qs), "inflation_adjusted_principal": float(F * qs),
        "accrued_interest": qbond.accruedAmount(qd(settle)) * float(qs) * face / 100,
        "next_coupon_amount": float(F * H * qn), "principal_at_maturity": float(F * max(R, Fraction(1))),
        "final_coupon_amount": float(F * H * R),
        "real_yield": ql_yield(qbond, clean, settle, "act/act-icma") * 100,
    }
    outputs = [
        Output("index_ratio", "ratio", ab(0.000005), "index ratio for the settlement date"),
        Output("inflation_adjusted_principal", "USD", ab(0.01),
               "inflation-adjusted principal of the face amount held, at settlement"),
        Output("accrued_interest", "USD", ab(0.01), "accrued interest payable at settlement on the face held"),
        Output("next_coupon_amount", "USD", ab(0.01),
               "interest Treasury pays on the next interest payment date on the face held"),
        Output("principal_at_maturity", "USD", ab(0.01),
               "principal Treasury repays at maturity on the face held, if the index ratio for the "
               "maturity date is the assumed one"),
        Output("final_coupon_amount", "USD", ab(0.01),
               "interest paid at maturity on the face held, under the same assumed index ratio"),
        Output("real_yield", "%", bp(0.1), "yield to maturity at the quoted price"),
    ]

    def alt(r_s, r_n, r_f=final_ratio, p_f=None, yld=None):
        return {"index_ratio": r_s, "inflation_adjusted_principal": face * r_s,
                "accrued_interest": b.accrued / 100 * r_s * face, "next_coupon_amount": face * half * r_n,
                "principal_at_maturity": face * (p_f if p_f is not None else max(r_f, 1.0)),
                "final_coupon_amount": face * half * r_f,
                **({"real_yield": yld} if yld is not None else {})}
    # a model that floors the ratio before maturity prices the adjusted dirty price against
    # unadjusted (floored) cash flows
    y_floor = b.yield_from_clean((clean + b.accrued) * ir_s, dirty_given=True) * 100
    variants = {
        "floored-before-maturity": alt(1.0, 1.0, yld=y_floor),
        "no-floor-at-maturity": {"principal_at_maturity": face * final_ratio},
        "final-coupon-floored": {"final_coupon_amount": face * half},
        "unrounded-index-ratio": alt(ratio(settle, rounded=False), ratio(nxt, rounded=False)),
        "no-interpolation": alt(ratio(settle, interp=False), ratio(nxt, interp=False)),
        "accrued-not-adjusted": {"accrued_interest": b.accrued / 100 * face},
    }
    try:
        variants["lag-2-months"] = alt(ratio(settle, lag=2), ratio(nxt, lag=2))
    except KeyError:  # the month a 2-month lag needs is not in the table
        pass
    return Instance(
        iid, AREA, 3, "bonds.tips-deflation-hard",
        instrument={"type": f"US Treasury Inflation-Protected Security ({term}-year TIPS)",
                    "coupon_rate_pct": coupon, "dated_date": iso(dated), "maturity_date": iso(maturity)},
        market={"settlement_date": iso(settle), "face_amount_usd": face, "clean_price": clean,
                "cpi_u_nsa": table, "assumed_index_ratio_at_maturity": final_ratio},
        question=("CPI-U has fallen since this TIPS was dated; the table holds every CPI-U (NSA) release you "
                  "need, including those for the next interest payment date. For the settlement date compute "
                  "the index ratio (index_ratio), the inflation-adjusted principal of the face held "
                  "(inflation_adjusted_principal) and the accrued interest the buyer pays "
                  "(accrued_interest). Then compute the interest Treasury pays on the next interest payment "
                  "date on that face (next_coupon_amount). If the index ratio for the maturity date turns "
                  "out to be the assumed one, what principal (principal_at_maturity) and what final interest "
                  "payment (final_coupon_amount) does Treasury pay on that face at maturity? Finally give the "
                  "yield to maturity at the quoted price (real_yield)."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, {k: v for k, v in variants.items() if v}),
        sources=[(f"answers: {VS} ACCRUED_INTEREST and YIELD_TO_MATURITY (real yield; VS-206: no par floor "
                  "before maturity), INDEX_RATIO cross-checked to 6e-6; own 31 CFR 356 App. B reference CPI "
                  "and five-decimal rounding for the ratios; principal floored at par only at maturity "
                  "(31 CFR 356.30)"),
                 ("check: QuantLib CPI.laggedFixing (USCPI, 3-month lag, linear) with exact-fraction "
                  "rounding, FixedRateBond.accruedAmount x ratio, BondFunctions.bondYield on the real price")],
    )


# ================================================================== 4. callable: deeply negative yield to worst (L3)

def build_callable_negative(rng: random.Random, iid: str) -> Instance:
    settle = rand_date(rng, date(2025, 1, 6), LAST_SETTLE - timedelta(400))
    hs = set(bond_holidays(settle - timedelta(5), settle + timedelta(5)))
    if not is_business(settle, hs):
        raise Redraw("settlement not a business day")
    years = rng.randint(12, 28)
    m = settle + timedelta(days=int(years * 365.25))
    maturity = date(m.year, m.month, rng.choice([1, 15, 15, 15, 30 if m.month != 2 else 28]))
    coupon = round(rng.uniform(6.0, 9.5) * 8) / 8
    b = Bond(coupon, maturity, settle, "30/360-us")
    if b.settle == b.prev or (b.next - settle).days < 5:
        raise Redraw("settles on or next to a coupon date")
    # discrete (on-the-date) calls: the first 7-14 months out, then annually, stepping down to par
    cds = b.flows
    firsts = [d for d in cds if 200 <= (d - settle).days <= 430]
    if not firsts:
        raise Redraw("no call date in range")
    c1 = rng.choice(firsts)
    k = cds.index(c1)
    n_calls = rng.randint(1, 3)
    call_dates = [cds[k + 2 * i] for i in range(n_calls) if k + 2 * i < len(cds) - 2]
    prem = round(coupon / 2 * rng.choice([0.0, 0.25, 0.5]), 3)
    n = len(call_dates)
    prices = [round(100 + prem * (1 - i / (n - 1)), 3) for i in range(n)] if n > 1 else [round(100 + prem, 3)]
    calls = list(zip(call_dates, prices))
    y1 = -rng.uniform(0.11, 0.22)
    c_bond = Bond(coupon, call_dates[0], settle, "30/360-us", redemption=prices[0])
    clean = round(c_bond.dirty(y1) - c_bond.accrued, 3)
    issue = add_months(b.prev, -6 * rng.randint(4, 20))
    own_ytm = b.yield_from_clean(clean)
    if not 0.005 < own_ytm < 0.08:
        raise Redraw("unrealistic yield to maturity")
    vs = vs_value({"product_type": "CORP_BOND", "coupon": coupon, "frequency": 2, "day_count": "THIRTY_360_US",
                   "issue_date": iso(issue), "maturity_date": iso(maturity), "settlement": iso(settle),
                   "clean_price": clean, "face": 1_000_000,
                   "measures": ["YIELD_TO_MATURITY", "YIELD_TO_WORST"],
                   "calls": [[iso(d), p, "ONE_TIME"] for d, p in calls]})
    vs_calls = {c[0]: c[2] for c in vs["call_yields"]}
    names = [f"yield_to_call_{i + 1}" for i in range(len(calls))]
    answers = {n: vs_calls[iso(d)] * 100 for n, d in zip(names, call_dates)}
    answers["yield_to_maturity"] = fk.measure(vs, "YIELD_TO_MATURITY") * 100
    answers["yield_to_worst"] = fk.measure(vs, "YIELD_TO_WORST") * 100
    answers["worst_date"] = vs["yield_to_worst_date"]
    check = {}
    for n, (d, p) in zip(names, calls):
        qb = ql_bond(coupon, d, settle, "30/360-us", redemption=p)
        check[n] = ql.BondFunctions.bondYield(qb, ql.BondPrice(clean, ql.BondPrice.Clean),
                                              ql.Thirty360(ql.Thirty360.USA), ql.Compounded, ql.Semiannual,
                                              qd(settle), 1e-13, 1000, -0.1) * 100
    check["yield_to_maturity"] = ql_yield(ql_bond(coupon, maturity, settle, "30/360-us"), clean, settle,
                                          "30/360-us") * 100
    cands = [(check[n], d) for n, (d, _) in zip(names, calls)] + [(check["yield_to_maturity"], maturity)]
    worst = min(cands, key=lambda x: (x[0], x[1]))
    check["yield_to_worst"], check["worst_date"] = worst[0], iso(worst[1])

    def alt(dc="30/360-us", comp=None, dirty_given=False, clamp=None):
        out = {}
        for n, (d, p) in zip(names, calls):
            v = Bond(coupon, d, settle, dc, redemption=p).yield_from_clean(clean, comp, dirty_given) * 100
            out[n] = max(v, clamp) if clamp is not None else v
        out["yield_to_maturity"] = Bond(coupon, maturity, settle, dc).yield_from_clean(clean, comp, dirty_given) * 100
        ws = min([(out[n], d) for n, (d, _) in zip(names, calls)] + [(out["yield_to_maturity"], maturity)],
                 key=lambda x: (x[0], x[1]))
        out["yield_to_worst"], out["worst_date"] = ws[0], iso(ws[1])
        return out
    variants = {
        "ignore-calls": {"yield_to_worst": check["yield_to_maturity"], "worst_date": iso(maturity)},
        "positive-yield-clamp": alt(clamp=0.0),
        "solver-floor-minus-5pct-per-period": alt(clamp=-10.0),
        "daycount-act-act-icma": alt(dc="act/act-icma"),
        "annual-not-semiannual": alt(comp=1),
        "clean-vs-dirty": alt(dirty_given=True),
    }
    # a model that refuses negative yields reports the lowest non-negative one as the worst
    pos = [(v, d) for v, d in cands if v >= 0]
    if pos:
        w = min(pos, key=lambda x: (x[0], x[1]))
        variants["ignore-negative-yields"] = {"yield_to_worst": w[0], "worst_date": iso(w[1])}
    outputs = [Output(n, "%", bp(0.5), f"yield to the call on {iso(d)} at {p}") for n, (d, p) in zip(names, calls)]
    outputs += [Output("yield_to_maturity", "%", bp(0.5), "yield to maturity"),
                Output("yield_to_worst", "%", bp(0.5), "yield to worst"),
                Output("worst_date", "date", ab(0.5), "redemption date that gives the yield to worst")]
    return Instance(
        iid, AREA, 3, "bonds.callable-negative-ytw-hard",
        instrument={"type": "US corporate bond, fixed coupon, callable", "coupon_rate_pct": coupon,
                    "issue_date": iso(issue), "maturity_date": iso(maturity),
                    "call_schedule": [{"call_date": iso(d), "call_price": p,
                                       "type": "on this date only (European), not make-whole"}
                                      for d, p in calls]},
        market={"settlement_date": iso(settle), "clean_price": clean},
        question=("The bond trades far above its call price shortly before its first call date. Using US "
                  "corporate bond market conventions, compute the yield to each call date ("
                  + ", ".join(names) + ", in schedule order), the yield to maturity (yield_to_maturity), "
                  "the yield to worst (yield_to_worst) and the redemption date that produces it (worst_date)."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[(f"answers: {VS} call_yields, YIELD_TO_MATURITY, YIELD_TO_WORST, yield_to_worst_date "
                  "(ONE_TIME calls; VS-203: no -5%-per-period solver floor)"),
                 ("check: QuantLib BondFunctions.bondYield (guess -10%) on FixedRateBond truncated at each "
                  "call date with redemption = call price, Thirty360(USA), semiannual")],
    )


# ================================================================== Treasury schedules with odd first coupons

def eom_dates(maturity: date, before: date) -> list[date]:
    """Regular (quasi-)coupon dates, semiannual, backward from maturity with Treasury's end-of-month
    rule, from the last one on or before `before` up to maturity."""
    eom = is_eom(maturity)
    out, k = [], 0
    while True:
        d = add_months(maturity, -6 * k, eom)
        out.append(d)
        if d <= before:
            return out[::-1]
        k += 1


def rolled_dates(maturity: date, anchor: date, before: date) -> list[date]:
    """The wrong schedule a model gets by rolling forward from `anchor` (first coupon or dated date)
    one six-month step at a time, clipping the day each time (no end-of-month rule)."""
    back, k = [], 1
    while True:
        d = add_months(anchor, -6 * k)
        back.append(d)
        if d <= before:
            break
        k += 1
    out, d = back[::-1], anchor
    while d < maturity - timedelta(7):
        out.append(d)
        d = add_months(d, 6)
    return out + [maturity]


class OddBond:
    """A semiannual act/act Treasury from its dated date, with a short or long first coupon,
    following 31 CFR 356 Appendix B: odd periods are measured in quasi-coupon periods."""

    def __init__(self, coupon: float, dated: date, maturity: date, first: date, settle: date,
                 quasi: list[date] | None = None):
        self.c, self.dated, self.mat, self.first, self.settle = coupon, dated, maturity, first, settle
        self.q = quasi or eom_dates(maturity, dated)  # quasi dates from <= dated to maturity
        if first not in self.q:
            raise Redraw("first coupon not on the schedule")
        self.pays = [d for d in self.q if d >= first]

    def _frac(self, a: date, b: date) -> float:
        """Coupon periods accrued from a to b (a < b), quasi-period by quasi-period."""
        tot = 0.0
        for q0, q1 in zip(self.q, self.q[1:]):
            lo, hi = max(q0, a), min(q1, b)
            if hi > lo:
                tot += (hi - lo).days / (q1 - q0).days
        return tot

    def cash(self, d: date) -> float:
        amt = self.c / 2 * (self._frac(self.dated, d) if d == self.first else 1.0)
        return amt + (100.0 if d == self.mat else 0.0)

    @property
    def first_coupon(self) -> float:
        return self.c / 2 * self._frac(self.dated, self.first)

    @property
    def accrued(self) -> float:
        prev = max([d for d in self.pays if d <= self.settle] + [self.dated])
        return self.c / 2 * self._frac(prev, self.settle)

    def dirty(self, y: float, treasury: bool = False) -> float:
        """Street convention: (1+y/2)^-(w+j) for the flow j whole quasi-periods after the next quasi
        date. `treasury`: 31 CFR 356 App. B's issue pricing, simple interest over the fraction w."""
        i = next(k for k, d in enumerate(self.q) if d > self.settle)
        w = (self.q[i] - self.settle).days / (self.q[i] - self.q[i - 1]).days
        tot = 0.0
        for d in self.pays:
            if d <= self.settle:
                continue
            j = self.q.index(d) - i
            if treasury:
                tot += self.cash(d) / (1 + y / 2) ** j / (1 + w * y / 2)
            else:
                tot += self.cash(d) / (1 + y / 2) ** (w + j)
        return tot

    def yield_from_clean(self, clean: float, treasury: bool = False) -> float:
        target, lo, hi = clean + self.accrued, -0.5, 1.0
        for _ in range(200):
            mid = (lo + hi) / 2
            if self.dirty(mid, treasury) > target:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2


def ql_odd_bond(coupon: float, dated: date, maturity: date, first: date, long_first: bool):
    args = [qd(dated), qd(maturity), ql.Period(6, ql.Months), ql.NullCalendar(), ql.Unadjusted, ql.Unadjusted,
            ql.DateGeneration.Backward, is_eom(maturity)]
    if long_first:
        args.append(qd(first))
    sch = ql.Schedule(*args)
    if sch[1] != qd(first):
        raise Redraw("QuantLib schedule disagrees on the first coupon")
    dc = ql.ActualActual(ql.ActualActual.ISMA, sch)
    return ql.FixedRateBond(0, 100.0, sch, [coupon / 100], dc), dc


def trade_and_settle(rng: random.Random, lo: date, hi: date) -> tuple[date, date, list[date]]:
    """A trade date in [lo, hi], often the business day before a holiday; T+1 regular settlement."""
    trade = rand_date(rng, lo, hi)
    if rng.random() < 0.5:
        hols = [h for h in SIFMA if lo < h <= hi]
        if hols:
            h = rng.choice(hols)
            trade = add_business_days(h, -1, SIFMA)
    hol = bond_holidays(trade - timedelta(10), trade + timedelta(15))
    hs = set(hol)
    if not is_business(trade, hs) or ambiguous_days(trade - timedelta(3), trade + timedelta(6)):
        raise Redraw("trade date not a business day, or near a day SIFMA and the federal calendar disagree on")
    return trade, add_business_days(trade, 1, hs), hol


# ================================================================== 5. odd first coupon, end of month (L3)

def build_odd_coupon(rng: random.Random, iid: str) -> Instance:
    tenor = rng.choice([2, 3, 5, 7, 10])
    # mostly Feb/Aug and 30th/31st pairs, where the end-of-month rule changes the quasi-coupon dates
    mat_month = rng.choice([2, 2, 2, 8, 8, 3, 9, 9, 4, 6, 11, 1, 7])
    my = rng.randint(2027, 2035)
    if my - tenor < 2024:
        raise Redraw("too early")
    maturity = date(my, mat_month, calendar.monthrange(my, mat_month)[1])
    dated = rand_date(rng, date(my - tenor, mat_month, 1) - timedelta(100), date(my - tenor, mat_month, 1) + timedelta(60))
    if dated.day in (1, 30, 31) or is_eom(dated) or dated.day >= 28 or dated > date(2028, 9, 30):
        raise Redraw("dated date on a quasi-coupon date")
    if dated.weekday() >= 5 or dated in set(us_holidays(dated.year)):
        raise Redraw("dated date not a business day")
    q = eom_dates(maturity, dated)
    r1 = q[1]
    long_first = (r1 - dated).days < 75 or rng.random() < 0.7
    first = q[2] if long_first else r1
    trade, settle, hol = trade_and_settle(rng, dated + timedelta(3), first - timedelta(12))
    if settle >= first or settle <= dated:
        raise Redraw("settles outside the first period")
    coupon = round(rng.uniform(1.5, 5.0) * 8) / 8
    y_pct = round(coupon + rng.uniform(-0.6, 0.6), 3)
    y = y_pct / 100
    ob = OddBond(coupon, dated, maturity, first, settle, q)
    dirty = ob.dirty(y)
    clean = dirty - ob.accrued

    qb, dc = ql_odd_bond(coupon, dated, maturity, first, long_first)
    s = qd(settle)
    ql.Settings.instance().evaluationDate = s
    ir = ql.InterestRate(y, dc, ql.Compounded, ql.Semiannual)
    q_first = next(c.amount() for c in qb.cashflows() if c.date() == qd(first))
    q_settle = np_busday(trade, 1, hol)
    outputs = [
        Output("settlement_date", "date", ab(0.5), "regular settlement date"),
        Output("accrued_interest", "per 100 face", ab(0.0001), "accrued interest at settlement per 100 face"),
        Output("first_coupon", "per 100 face", ab(0.0001), "amount of the first interest payment per 100 face"),
        Output("clean_price", "per 100 face", ab(0.002),
               "clean price per 100 face at the given yield (street convention)"),
    ]
    answers = {"settlement_date": iso(settle), "accrued_interest": ob.accrued, "first_coupon": ob.first_coupon,
               "clean_price": clean}
    check = {"settlement_date": iso(q_settle), "accrued_interest": qb.accruedAmount(s), "first_coupon": q_first,
             "clean_price": ql.BondFunctions.cleanPrice(qb, ir, s)}

    def alt_bond(sd=settle, quasi=None, first_=first):
        o = OddBond(coupon, dated, maturity, first_, sd, quasi or eom_dates(maturity, dated))
        return {"settlement_date": iso(sd), "accrued_interest": o.accrued, "first_coupon": o.first_coupon,
                "clean_price": o.dirty(y) - o.accrued}
    variants = {
        "settle-T+0": alt_bond(sd=trade),
        "settle-T+2": alt_bond(sd=add_business_days(trade, 2, set(hol))),
        "ignore-holiday": alt_bond(sd=np_busday(trade, 1, [])),
    }
    # regular-period assumption: a full coupon and accrual from the previous quasi-coupon date
    rb = Bond(coupon, maturity, settle, "act/act-icma")
    variants["regular-first-period"] = {"accrued_interest": rb.accrued, "first_coupon": coupon / 2,
                                        "clean_price": rb.dirty(y) - rb.accrued}
    # accrue from the dated date on actual days over a 182.5-day half year
    variants["simple-interest-first-fraction"] = {"clean_price": ob.dirty(y, treasury=True) - ob.accrued}
    variants["accrued-actual-365"] = {"accrued_interest": coupon / 2 * (settle - dated).days / 182.5}
    wrong = rolled_dates(maturity, first, dated)
    if wrong != q and first in wrong:
        try:
            variants["no-eom-rule"] = {k: v for k, v in alt_bond(quasi=wrong).items() if k != "settlement_date"}
        except (StopIteration, ValueError, IndexError):
            pass
    tenor_word = {2: "2-year", 3: "3-year", 5: "5-year", 7: "7-year", 10: "10-year"}[tenor]
    return Instance(
        iid, AREA, 3, "bonds.treasury-odd-coupon-hard",
        instrument={"type": f"US Treasury note (original {tenor_word})", "coupon_rate_pct": coupon,
                    "dated_date": iso(dated), "first_interest_payment_date": iso(first),
                    "maturity_date": iso(maturity)},
        market={"trade_date": iso(trade), "yield_to_maturity_pct": y_pct},
        question=("You buy the note on the trade date for regular settlement at the given yield. Give the "
                  "settlement date (settlement_date), the accrued interest per 100 face at settlement "
                  "(accrued_interest), the amount of the first interest payment per 100 face (first_coupon) "
                  "and the clean price per 100 face at that yield (clean_price)."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[("answers: own 31 CFR 356 App. B odd-first-coupon formulas (quasi-coupon periods, "
                  "end-of-month schedule), T+1 on US federal holidays"),
                 ("check: QuantLib FixedRateBond on a Backward EOM Schedule (firstDate for a long first "
                  "coupon), ActualActual(ISMA, schedule), BondFunctions.cleanPrice; numpy.busday_offset"),
                 (f"not used: {VS} walks month-end schedules without the end-of-month rule (e.g. accrues "
                  "from Aug 28 on an Aug 31 maturity); a VS item is needed before it can be the source")],
    )


# ================================================================== 6. prose term sheet (L4)

NUM_WORDS = {1: "one", 2: "two", 3: "three", 5: "five", 7: "seven", 10: "ten"}
FRAC_WORDS = {0: "", 0.125: "and one-eighth", 0.25: "and one-quarter", 0.375: "and three-eighths",
              0.5: "and one-half", 0.625: "and five-eighths", 0.75: "and three-quarters",
              0.875: "and seven-eighths"}
UNITS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]


def coupon_words(c: float) -> str:
    w = UNITS[int(c)]
    f = FRAC_WORDS[round(c - int(c), 3)]
    return f"{w} {f} percent".replace("  ", " ") if f else f"{w} percent"


def face_words(face: int) -> str:
    mm = face / 1_000_000
    return f"${mm:g} million" if mm >= 1 else f"${face:,}"


def long_date(d: date) -> str:
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def build_term_sheet(rng: random.Random, iid: str) -> Instance:
    tenor = rng.choice([2, 3, 5, 7, 7, 10])
    month = rng.choice([2, 2, 2, 8, 4, 10, 6, 12, 9, 3, 11, 5])
    my = rng.choice([2028, 2032]) if month == 2 and rng.random() < 0.6 else rng.randint(2027, 2035)
    maturity = date(my, month, calendar.monthrange(my, month)[1])
    iy = my - tenor
    dated = date(iy, month, calendar.monthrange(iy, month)[1])
    if not date(2020, 1, 1) <= dated <= date(2027, 12, 31):
        raise Redraw("dated date out of range")
    q = eom_dates(maturity, dated)
    if q[0] != dated:
        raise Redraw("dated date not on the end-of-month schedule")
    lo = max(dated + timedelta(20), date(2025, 1, 6))
    hi = min(maturity - timedelta(400), LAST_SETTLE - timedelta(5))
    if hi <= lo:
        raise Redraw("no trade window")
    trade, settle, hol = trade_and_settle(rng, lo, hi)
    hs = set(hol)
    coupon = round(rng.uniform(1.0, 5.0) * 8) / 8
    ob = OddBond(coupon, dated, maturity, q[1], settle, q)
    if settle in ob.pays or (min(d for d in ob.pays if d > settle) - settle).days < 3:
        raise Redraw("settles on a coupon date")
    y0 = max(0.5, coupon + rng.uniform(-1.2, 1.2)) / 100
    clean_true = ob.dirty(y0) - ob.accrued
    px = math.floor(clean_true * 128) / 128
    quote = to_32nds(px, rng)
    face = rng.choice([2, 5, 7.5, 10, 25, 50]) * 1_000_000
    face = int(face)
    side = rng.choice(["buy", "sell"])
    y = ob.yield_from_clean(px)
    acc = ob.accrued
    # check: QuantLib on the EOM schedule
    qb, dc = ql_odd_bond(coupon, dated, maturity, q[1], False)
    s = qd(settle)
    ql.Settings.instance().evaluationDate = s
    pq = float(parse_32nds_check(quote))
    q_acc = qb.accruedAmount(s)
    q_y = ql.BondFunctions.bondYield(qb, ql.BondPrice(pq, ql.BondPrice.Clean), dc, ql.Compounded,
                                     ql.Semiannual, s, 1e-13, 500, 0.04)
    q_settle = np_busday(trade, 1, hol)
    outputs = [
        Output("settlement_date", "date", ab(0.5), "settlement date"),
        Output("accrued_interest", "per 100 face", ab(0.0001), "accrued interest per 100 face"),
        Output("yield_to_maturity", "%", bp(0.2), "yield to maturity at the traded price (street convention)"),
        Output("invoice_amount", "USD", ab(0.01), "total cash paid at settlement for the face traded"),
    ]
    answers = {"settlement_date": iso(settle), "accrued_interest": acc, "yield_to_maturity": y * 100,
               "invoice_amount": (parse_32nds(quote) + acc) * face / 100}
    check = {"settlement_date": iso(q_settle), "accrued_interest": q_acc, "yield_to_maturity": q_y * 100,
             "invoice_amount": float((Fraction(pq) + Fraction(q_acc)) * face / 100)}

    def alt(sd=settle, price=px, quasi=None, dcnt=None):
        o = OddBond(coupon, dated, maturity, (quasi or q)[1], sd, quasi or q)
        a = o.accrued
        if dcnt == "30/360":
            a = Bond(coupon, maturity, sd, "30/360-us").accrued
        return {"settlement_date": iso(sd), "accrued_interest": a,
                "yield_to_maturity": o.yield_from_clean(price) * 100, "invoice_amount": (price + a) * face / 100}
    variants = {
        "settle-T+0": alt(sd=trade),
        "settle-T+2": alt(sd=add_business_days(trade, 2, hs)),
        "ignore-holiday": alt(sd=np_busday(trade, 1, [])),
        "dash-read-as-decimal": alt(price=float(quote.split("-")[0]) + int(quote.split("-")[1][:2]) / 100),
        "daycount-30-360": {"accrued_interest": Bond(coupon, maturity, settle, "30/360-us").accrued},
        "simple-interest-first-fraction": {"yield_to_maturity": ob.yield_from_clean(px, treasury=True) * 100},
    }
    if "+" in quote or "/" in quote:
        variants["fraction-of-32nd-ignored"] = alt(price=math.floor(px * 32) / 32)
    wrong = rolled_dates(maturity, dated, dated - timedelta(1))
    if wrong != q:
        try:
            variants["no-eom-rule"] = {k: v for k, v in alt(quasi=[dated] + [d for d in wrong if d > dated]).items()
                                       if k != "settlement_date"}
        except (StopIteration, ValueError, IndexError, Redraw):
            pass
    verb = "bought" if side == "buy" else "sold"
    tenor_w = NUM_WORDS[tenor]
    sheet = (f"Issued by the U.S. Treasury on {long_date(dated)}, the {frac_str(coupon)}% {tenor_w}-year notes "
             f"(the \"Notes\") bear interest at the rate of {coupon_words(coupon)} per annum, payable "
             f"semiannually, and mature on {long_date(maturity)}. The Notes are not subject to call "
             f"for redemption prior to maturity.")
    ticket = (f"{trade.strftime('%a %d-%b-%Y')}: {verb} {face_words(face)} face of the "
              f"{frac_str(coupon)}s of {maturity.strftime('%b-%y')} @ {quote}, regular settlement.")
    return Instance(
        iid, AREA, 4, "bonds.treasury-term-sheet-hard",
        instrument={"term_sheet": sheet},
        market={"trade_ticket": ticket},
        question=("From the term sheet and the trade ticket (price in 32nds), compute the settlement date "
                  "(settlement_date), the accrued interest per 100 face (accrued_interest), the yield to "
                  "maturity at the traded price (yield_to_maturity) and the invoice amount in dollars "
                  "(invoice_amount)."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[("answers: own Treasury conventions: end-of-month semiannual schedule from the maturity, "
                  "act/act (31 CFR 356 App. B), T+1 on US federal holidays, 32nds parser"),
                 ("check: QuantLib FixedRateBond on a Backward EOM Schedule, ActualActual(ISMA, schedule), "
                  "BondFunctions.bondYield; numpy.busday_offset; exact-fraction 32nds parser"),
                 (f"not used: {VS} walks month-end schedules without the end-of-month rule; a VS item is "
                  "needed before it can be the source")],
    )


for _t in (
    Template("bonds.tbill-investment-rate-hard", AREA, 3, build_tbill_hard,
             "52-week bill investment rate (CFR quadratic, 366-day years), conventions unstated"),
    Template("bonds.frn-payment-hard", AREA, 3, build_frn_hard,
             "Treasury FRN accrued and interest payment, reset/floor/lockout unstated"),
    Template("bonds.tips-deflation-hard", AREA, 3, build_tips_hard,
             "TIPS under deflation: unfloored ratio before maturity, par floor at maturity"),
    Template("bonds.callable-negative-ytw-hard", AREA, 3, build_callable_negative,
             "callable far above its call price: deeply negative yield to worst"),
    Template("bonds.treasury-odd-coupon-hard", AREA, 3, build_odd_coupon,
             "Treasury odd first coupon on an end-of-month schedule, T+1, price from yield"),
    Template("bonds.treasury-term-sheet-hard", AREA, 4, build_term_sheet,
             "prose term sheet + 32nds ticket: infer schedule, day count, settlement; yield and invoice"),
):
    register(Template(_t.name, _t.area, _t.level, retrying(_t.build), _t.description))
