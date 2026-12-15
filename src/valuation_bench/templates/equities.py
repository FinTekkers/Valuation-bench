"""Equities and ETFs: returns, corporate-action adjustment, performance, risk, look-through.

Every answer is computed twice:

* ``answers`` by a direct first-principles implementation (share-count reinvestment, sorted
  tails, Newton XIRR, explicit sums), and
* ``check`` by a different formulation (total-return index chained with exact fractions,
  backward recursion, counting-based quantiles, bisection XIRR, Cholesky/matrix algebra).

Conventions are stated explicitly in ``instrument``/``market`` except in
``equities.total-return-implied-ex-date`` (level 3), which deliberately leaves the US ex-date
rule implicit: dividends are given with record and pay dates only, and under US T+1 settlement
(since 28 May 2024) the ex-date is the record date. All dates there are 2025 or later.

Templates
---------
1 ``equities.price-vs-total-return``    price return and total return, dividends reinvested at
                                         the ex-date close
1 ``equities.etf-look-through``          exposure to one name through direct, ETF and nested ETF
                                         holdings
2 ``equities.split-dividend-adjustment`` CRSP-style backward adjustment factor and adjusted close
                                         (forward or reverse split, regular and special dividend)
2 ``equities.twr-vs-mwr``                time-weighted vs money-weighted (XIRR) return with flows
2 ``equities.historical-var-es``         1-day historical VaR and ES at 95% and 99%
2 ``equities.parametric-var``            normal (variance-covariance) VaR for a stock portfolio
3 ``equities.total-return-implied-ex-date`` total return when only record/pay dates are given
4 ``equities.messy-total-return``        clean an unsorted table with a duplicate and a gap, then
                                         compute total return
"""
from __future__ import annotations

import datetime as dt
import heapq
import itertools
import math
import random
from fractions import Fraction

import numpy as np

from ..core import Instance, Output, Template, Tolerance, register

AREA = "equities"
PCT = Tolerance("bp", 0.5)  # 0.005 percentage points on a % output


# ---------------------------------------------------------------- shared helpers

def _variants(outputs: list[Output], answers: dict, raw: dict[str, dict]) -> dict[str, dict]:
    """Keep only variant outputs that differ from the answer by more than the tolerance."""
    out: dict[str, dict] = {}
    for vname, vals in raw.items():
        keep = {}
        for o in outputs:
            if o.name not in vals:
                continue
            v, a = vals[o.name], answers[o.name]
            if abs(v - a) > o.tolerance.allowance(a, o.unit):
                keep[o.name] = v
        if keep:
            out[vname] = keep
    return out


def _weekdays(start: dt.date, n: int) -> list[dt.date]:
    days, d = [], start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += dt.timedelta(days=1)
    return days


def _start_date(rng: random.Random, lo: int = 2021, hi: int = 2033) -> dt.date:
    return dt.date(rng.randint(lo, hi), rng.randint(1, 12), rng.randint(1, 28))


def _price_path(rng: random.Random, n: int, s0: float, vol: float,
                drops: dict[int, float] | None = None) -> list[float]:
    """Daily closes (2 dp) from a lognormal walk; `drops` subtracts a dividend on ex-date index."""
    drops = drops or {}
    p, out = s0, []
    for i in range(n):
        if i:
            p *= math.exp(rng.gauss(0.0003, vol / math.sqrt(252)))
            p -= drops.get(i, 0.0)
        out.append(round(p, 2))
    return out


def _iso(d: dt.date) -> str:
    return d.isoformat()


def _tr_shares(closes: dict[dt.date, float], divs: list[tuple[dt.date, float]],
               start: dt.date, end: dt.date) -> float:
    """Total return by share count: each dividend buys more shares at its reinvestment-date close."""
    shares = 1.0
    for d, amt in sorted(divs):
        if start < d <= end:
            shares *= 1.0 + amt / closes[d]
    return shares * closes[end] / closes[start] - 1.0


def _tr_index(closes: dict[dt.date, float], divs: list[tuple[dt.date, float]],
              start: dt.date, end: dt.date) -> float:
    """Total return by chaining daily (P_t + D_t) / P_{t-1} in exact fractions."""
    dmap: dict[dt.date, Fraction] = {}
    for d, amt in divs:
        dmap[d] = dmap.get(d, Fraction(0)) + Fraction(str(amt))
    days = sorted(d for d in closes if start <= d <= end)
    idx = Fraction(1)
    for prev, cur in itertools.pairwise(days):
        idx *= (Fraction(str(closes[cur])) + dmap.get(cur, Fraction(0))) / Fraction(str(closes[prev]))
    return float(idx - 1)


def _dividend_schedule(rng: random.Random, n: int, s0: float, count: int,
                       pay_lag: tuple[int, int] = (8, 15)) -> list[tuple[int, int, float]]:
    """(ex index, pay index, amount) with ex and pay inside the window."""
    out = []
    lo = 3
    span = (n - 4 - pay_lag[1]) // count
    for k in range(count):
        ex = rng.randint(lo + k * span, lo + (k + 1) * span - 1)
        pay = ex + rng.randint(*pay_lag)
        amt = round(s0 * rng.uniform(0.003, 0.012), 2)
        out.append((ex, pay, amt))
    return out


# ---------------------------------------------------------------- price vs total return (L1)

def _build_total_return(rng: random.Random, iid: str) -> Instance:
    n = rng.randint(35, 50)
    s0 = round(rng.uniform(25, 400), 2)
    days = _weekdays(_start_date(rng), n)
    sched = _dividend_schedule(rng, n, s0, rng.choice((1, 2)))
    closes_l = _price_path(rng, n, s0, rng.uniform(0.15, 0.4), {ex: a for ex, _, a in sched})
    closes = dict(zip(days, closes_l))
    ex_divs = [(days[ex], a) for ex, _, a in sched]
    pay_divs = [(days[pay], a) for _, pay, a in sched]
    start, end = days[0], days[-1]

    outputs = [
        Output("price_return", "%", PCT, "close-to-close price return from the first to the last date"),
        Output("total_return", "%", PCT,
               "total return with each cash dividend reinvested at the close on its ex-date"),
    ]
    pr = 100 * (closes[end] / closes[start] - 1)
    answers = {"price_return": pr, "total_return": 100 * _tr_shares(closes, ex_divs, start, end)}
    check = {"price_return": 100 * float(Fraction(str(closes[end])) / Fraction(str(closes[start])) - 1),
             "total_return": 100 * _tr_index(closes, ex_divs, start, end)}
    variants = _variants(outputs, answers, {
        "price-return-only": {"total_return": pr},
        "dividend-on-pay-date": {"total_return": 100 * _tr_shares(closes, pay_divs, start, end)},
    })
    return Instance(
        iid, AREA, 1, "equities.price-vs-total-return",
        instrument={"type": "common stock", "currency": "USD", "ticker": "XYZ"},
        market={
            "closes": [{"date": _iso(d), "close": closes[d]} for d in days],
            "cash_dividends": [{"ex_date": _iso(days[ex]), "pay_date": _iso(days[pay]),
                                "amount_per_share": a} for ex, pay, a in sched],
        },
        question=(f"An investor holds XYZ from the close on {_iso(start)} to the close on {_iso(end)}. "
                  "Compute the price return and the total return over the period. For the total "
                  "return, each cash dividend is reinvested in XYZ shares at the closing price on "
                  "its ex-date (no taxes or costs; fractional shares allowed)."),
        outputs=outputs, answers=answers, check=check, variants=variants,
        sources=["answers: share-count reinvestment at ex-date close",
                 "check: total-return index chained daily as (P_t + D_t)/P_{t-1} in exact fractions"],
    )


# ---------------------------------------------------------------- implied ex-date (L3)

def _build_total_return_implied(rng: random.Random, iid: str) -> Instance:
    n = rng.randint(35, 50)
    s0 = round(rng.uniform(25, 400), 2)
    days = _weekdays(_start_date(rng, 2025, 2034), n)
    sched = _dividend_schedule(rng, n, s0, rng.choice((1, 2)))
    # record date = ex-date under T+1 (the ex index from the schedule is the record index)
    closes_l = _price_path(rng, n, s0, rng.uniform(0.15, 0.4), {ex: a for ex, _, a in sched})
    closes = dict(zip(days, closes_l))
    start, end = days[0], days[-1]
    ex_divs = [(days[ex], a) for ex, _, a in sched]
    t2_divs = [(days[ex - 1], a) for ex, _, a in sched]
    pay_divs = [(days[pay], a) for _, pay, a in sched]
    outputs = [Output("total_return", "%", PCT,
                      "total return with dividends reinvested at the ex-date close")]
    answers = {"total_return": 100 * _tr_shares(closes, ex_divs, start, end)}
    check = {"total_return": 100 * _tr_index(closes, ex_divs, start, end)}
    variants = _variants(outputs, answers, {
        "price-return-only": {"total_return": 100 * (closes[end] / closes[start] - 1)},
        "dividend-on-pay-date": {"total_return": 100 * _tr_shares(closes, pay_divs, start, end)},
        "ex-date-t+2-rule": {"total_return": 100 * _tr_shares(closes, t2_divs, start, end)},
    })
    return Instance(
        iid, AREA, 3, "equities.total-return-implied-ex-date",
        instrument={"type": "common stock", "listing": "NYSE (US regular-way settlement)",
                    "currency": "USD", "ticker": "XYZ"},
        market={
            "closes": [{"date": _iso(d), "close": closes[d]} for d in days],
            "cash_dividends": [{"declared": _iso(days[max(0, ex - 10)] - dt.timedelta(days=20)),
                                "record_date": _iso(days[ex]), "pay_date": _iso(days[pay]),
                                "amount_per_share": a} for ex, pay, a in sched],
            "note": "every date in the window is a trading day; there are no holidays in it",
        },
        question=(f"An investor holds XYZ from the close on {_iso(start)} to the close on {_iso(end)}. "
                  "Compute the total return, reinvesting each cash dividend in XYZ at the closing "
                  "price on the dividend's ex-date (work out the ex-date from the US market rules "
                  "in force on those dates). No taxes or costs; fractional shares allowed."),
        outputs=outputs, answers=answers, check=check, variants=variants,
        sources=["ex-date = record date (US T+1 settlement since 2024-05-28)",
                 "answers: share-count reinvestment", "check: exact-fraction total-return index"],
    )


# ---------------------------------------------------------------- messy table (L4)

def _build_messy_total_return(rng: random.Random, iid: str) -> Instance:
    n = rng.randint(22, 30)
    s0 = round(rng.uniform(950, 1100) if rng.random() < 0.5 else rng.uniform(25, 400), 2)
    days_all = _weekdays(_start_date(rng), n + 1)
    sched = _dividend_schedule(rng, n + 1, s0, 1, pay_lag=(3, 6))
    ex_i = sched[0][0]
    closes_l = _price_path(rng, n + 1, s0, rng.uniform(0.15, 0.4), {ex_i: sched[0][2]})
    # drop one interior non-dividend day (a vendor gap)
    gap = rng.choice([i for i in range(2, n - 1) if i not in (ex_i, ex_i - 1)])
    keep = [i for i in range(n + 1) if i != gap]
    days = [days_all[i] for i in keep]
    closes = {days_all[i]: closes_l[i] for i in keep}
    amt = sched[0][2]
    ex_day = days_all[ex_i]
    start, end = days[0], days[-1]

    rows = []
    for d in days:
        c = closes[d]
        close_s = f"{c:,.2f}" if rng.random() < 0.5 else f"{c:.2f}"
        if rng.random() < 0.2:
            close_s = "$" + close_s
        rows.append(f"{d.isoformat()}|{close_s}|{amt:.2f}" if d == ex_day
                    else f"{d.isoformat()}|{close_s}|")
    dup = next(r for r in rows if r.startswith(ex_day.isoformat()))
    rows.append(dup)  # duplicated dividend row
    rng.shuffle(rows)
    # make sure the table does not happen to start/end on the true endpoints
    while rows[0].startswith(start.isoformat()) or rows[-1].startswith(end.isoformat()):
        rng.shuffle(rows)
    first_d = dt.date.fromisoformat(rows[0].split("|")[0])
    last_d = dt.date.fromisoformat(rows[-1].split("|")[0])

    outputs = [Output("total_return", "%", PCT,
                      "total return from the earliest to the latest date in the table, "
                      "dividend reinvested at its ex-date close")]
    divs = [(ex_day, amt)]
    answers = {"total_return": 100 * _tr_shares(closes, divs, start, end)}
    check = {"total_return": 100 * _tr_index(closes, divs, start, end)}
    raw = {
        "price-return-only": {"total_return": 100 * (closes[end] / closes[start] - 1)},
        "duplicate-dividend-counted": {"total_return": 100 * _tr_shares(closes, divs + divs, start, end)},
    }
    if first_d < last_d:  # a model that took the first and last rows as the endpoints
        raw["unsorted-endpoints"] = {"total_return": 100 * _tr_shares(closes, divs, first_d, last_d)}
    return Instance(
        iid, AREA, 4, "equities.messy-total-return",
        instrument={"type": "common stock", "currency": "USD", "ticker": "XYZ"},
        market={
            "vendor_extract": {
                "format": "date|close|dividend (dividend column holds a cash dividend whose ex-date "
                          "is that row's date, blank if none)",
                "rows": rows,
            },
            "note": "raw vendor file: rows are not sorted, may contain an exact duplicate, may use "
                    "thousands separators or a $ sign, and the vendor omits days it has no data for",
        },
        question=("Clean the vendor extract, then compute XYZ's total return from the close on the "
                  "earliest date in the file to the close on the latest date, reinvesting the cash "
                  "dividend in XYZ at the close on its ex-date. Each dividend is paid once per share; "
                  "use only the data provided."),
        outputs=outputs, answers=answers, check=check, variants=_variants(outputs, answers, raw),
        sources=["answers: de-duplicated, sorted, share-count reinvestment",
                 "check: exact-fraction total-return index over the cleaned rows"],
    )


# ---------------------------------------------------------------- split/dividend adjustment (L2)

def crsp_factor(closes: list[float], events: list[tuple[str, int, float]], target_i: int,
                prev_close: bool = True) -> float:
    """Backward factor for day `target_i`: events are (kind, ex-date index, split ratio or dividend)."""
    f = 1.0
    for kind, i, x in events:
        if i <= target_i:
            continue
        if kind == "split":
            f /= x
        else:
            ref = closes[i - 1] if prev_close else closes[i]
            f *= 1 - x / ref
    return f


SPLITS = [(2, 1), (3, 1), (4, 1), (3, 2), (1, 5), (1, 10), (1, 8)]  # (new shares, old shares)


def _build_adjustment(rng: random.Random, iid: str) -> Instance:
    n = rng.randint(30, 40)
    days = _weekdays(_start_date(rng), n)
    new, old = rng.choice(SPLITS)
    ratio = new / old  # price divides by this on the split ex-date
    s0 = round(rng.uniform(30, 250) * ratio if ratio > 1 else rng.uniform(1.5, 12), 2)
    idx = sorted(rng.sample(range(5, n - 2), 3))
    rng.shuffle(idx)
    split_i, div_i, spec_i = idx
    special = rng.random() < 0.6
    # dividends are quoted in the share units in force on their ex-date
    vol = rng.uniform(0.15, 0.35)
    p, closes = s0, []
    reg_amt = spec_amt = 0.0
    for i in range(n):
        if i:
            p *= math.exp(rng.gauss(0.0003, vol / math.sqrt(252)))
        if i == split_i:
            p /= ratio
        if i == div_i:
            reg_amt = round(p * rng.uniform(0.004, 0.01), 2)
            p -= reg_amt
        if special and i == spec_i:
            spec_amt = round(p * rng.uniform(0.03, 0.08), 2)
            p -= spec_amt
        closes.append(round(p, 2))
    target_i = rng.randint(0, min(idx) - 1)
    events = [("split", split_i, ratio)]
    events.append(("dividend", div_i, reg_amt))
    if special:
        events.append(("dividend", spec_i, spec_amt))

    def factor(evts, prev_close=True):
        return crsp_factor(closes, evts, target_i, prev_close)

    def factor_check(evts):
        # walk backwards from the last day, one day at a time, in exact fractions
        by_day: dict[int, list] = {}
        for e in evts:
            by_day.setdefault(e[1], []).append(e)
        f = Fraction(1)
        for i in range(n - 1, target_i, -1):
            for kind, _, x in by_day.get(i, []):
                if kind == "split":
                    f *= Fraction(old, new)
                else:
                    f *= (Fraction(str(closes[i - 1])) - Fraction(str(x))) / Fraction(str(closes[i - 1]))
        return float(f)

    raw_close = closes[target_i]
    F = factor(events)
    outputs = [
        Output("adjustment_factor", "ratio", Tolerance("relative", 1e-5),
               "cumulative backward factor applied to the raw close on the target date"),
        Output("adjusted_close", "USD", Tolerance("relative", 1e-5), "adjusted close on the target date"),
    ]
    answers = {"adjustment_factor": F, "adjusted_close": raw_close * F}
    Fc = factor_check(events)
    check = {"adjustment_factor": Fc, "adjusted_close": float(Fraction(str(raw_close)) * Fraction(Fc))}
    no_split = factor([e for e in events if e[0] != "split"])
    no_div = factor([e for e in events if e[0] == "split"])
    ex_close = factor(events, prev_close=False)
    no_special = factor(events[:2])
    raw = {
        "forgot-split": {"adjustment_factor": no_split, "adjusted_close": raw_close * no_split},
        "ignore-dividends": {"adjustment_factor": no_div, "adjusted_close": raw_close * no_div},
        "dividend-factor-on-ex-date-close": {"adjustment_factor": ex_close,
                                             "adjusted_close": raw_close * ex_close},
        "split-ratio-inverted": {"adjustment_factor": F * ratio * ratio,
                                 "adjusted_close": raw_close * F * ratio * ratio},
    }
    if special:
        raw["ignore-special-dividend"] = {"adjustment_factor": no_special,
                                          "adjusted_close": raw_close * no_special}
    split_desc = (f"{new}-for-{old} split" if ratio > 1 else f"1-for-{old} reverse split")
    actions = [{"ex_date": _iso(days[split_i]), "type": "split", "description": split_desc,
                "new_shares": new, "old_shares": old}]
    actions.append({"ex_date": _iso(days[div_i]), "type": "regular cash dividend",
                    "amount_per_share": reg_amt})
    if special:
        actions.append({"ex_date": _iso(days[spec_i]), "type": "special cash dividend",
                        "amount_per_share": spec_amt})
    actions.sort(key=lambda a: a["ex_date"])
    return Instance(
        iid, AREA, 2, "equities.split-dividend-adjustment",
        instrument={"type": "common stock", "currency": "USD", "ticker": "XYZ"},
        market={
            "raw_closes": [{"date": _iso(d), "close": c} for d, c in zip(days, closes)],
            "corporate_actions": actions,
            "dividend_units": "each dividend amount is per share as the shares existed on its ex-date",
        },
        question=(f"Back-adjust XYZ's price history to the last date ({_iso(days[-1])}) using the "
                  "CRSP/Yahoo multiplicative convention: for a split of N new shares for M old shares, "
                  "multiply every close before the ex-date by M/N; for a cash dividend D (regular or "
                  "special), multiply every close before the ex-date by (1 - D / C), where C is the raw "
                  "close on the trading day immediately before the ex-date. Factors compound. Give the "
                  f"cumulative adjustment factor for {_iso(days[target_i])} and that day's adjusted close."),
        outputs=outputs, answers=answers, check=check,
        variants=_variants(outputs, answers, raw),
        sources=["answers: product of per-event factors",
                 "check: day-by-day backward recursion in exact fractions"],
    )


# ---------------------------------------------------------------- TWR vs MWR (L2)

def xirr_newton(flows: list[tuple[dt.date, float]]) -> float:
    """Annual IRR with ACT/365 exponents, by Newton's method."""
    d0 = flows[0][0]
    ts = [((d - d0).days / 365.0, cf) for d, cf in flows]
    r = 0.05
    for _ in range(100):
        f = sum(cf * (1 + r) ** -t for t, cf in ts)
        df = sum(-t * cf * (1 + r) ** (-t - 1) for t, cf in ts)
        step = f / df
        r -= step
        if abs(step) < 1e-13:
            return r
    raise ArithmeticError("xirr did not converge")


def xirr_bisect(flows: list[tuple[dt.date, float]], lo: float = -0.95, hi: float = 5.0) -> float:
    d0 = flows[0][0]
    ts = [((d - d0).days / 365.0, cf) for d, cf in flows]

    def npv(r):
        return sum(cf / (1 + r) ** t for t, cf in ts)

    flo = npv(lo)
    for _ in range(200):
        mid = (lo + hi) / 2
        fm = npv(mid)
        if (fm > 0) == (flo > 0):
            lo, flo = mid, fm
        else:
            hi = mid
    return (lo + hi) / 2


def _build_twr_mwr(rng: random.Random, iid: str) -> Instance:
    start = _start_date(rng, 2021, 2032)
    k = rng.randint(2, 4)
    total_days = rng.randint(300, 760)
    cuts = sorted(rng.sample(range(20, total_days - 20), k))
    dates = [start] + [start + dt.timedelta(days=c) for c in cuts] + [start + dt.timedelta(days=total_days)]
    v0 = round(rng.uniform(0.2, 5.0), 1) * 1_000_000
    vals = [v0]
    flows = []
    v = v0
    for i in range(1, len(dates)):
        yrs = (dates[i] - dates[i - 1]).days / 365
        v *= math.exp(rng.gauss(0.06 * yrs, 0.18 * math.sqrt(yrs)))
        v = round(v, 2)
        vals.append(v)
        if i < len(dates) - 1:
            f = round(v * rng.choice((-1, 1, 1)) * rng.uniform(0.05, 0.4), -3)
            flows.append(f)
            v += f
    sub = []
    base = v0
    for i in range(1, len(dates)):
        sub.append(vals[i] / base - 1)
        if i < len(dates) - 1:
            base = vals[i] + flows[i - 1]
    twr = math.prod(1 + s for s in sub) - 1
    twr_log = math.expm1(sum(math.log(vals[i] / (v0 if i == 1 else vals[i - 1] + flows[i - 2]))
                             for i in range(1, len(dates))))
    inv = [(dates[0], -v0)] + [(dates[i + 1], -flows[i]) for i in range(k)] + [(dates[-1], vals[-1])]
    mwr = xirr_newton(inv)
    mwr_b = xirr_bisect(inv)
    T = total_days
    dietz = (vals[-1] - v0 - sum(flows)) / (v0 + sum(f * (T - c) / T for f, c in zip(flows, cuts)))
    outputs = [
        Output("twr", "%", PCT, "cumulative (not annualised) time-weighted return over the whole period"),
        Output("mwr", "%", Tolerance("bp", 1.0), "money-weighted return: annualised XIRR"),
    ]
    answers = {"twr": 100 * twr, "mwr": 100 * mwr}
    check = {"twr": 100 * twr_log, "mwr": 100 * mwr_b}
    raw = {
        "linking-error": {"twr": 100 * sum(sub)},
        "ignore-flows": {"twr": 100 * (vals[-1] / v0 - 1)},
        "modified-dietz-not-xirr": {"mwr": 100 * dietz},
    }
    return Instance(
        iid, AREA, 2, "equities.twr-vs-mwr",
        instrument={"type": "equity portfolio", "currency": "USD"},
        market={
            "start": {"date": _iso(dates[0]), "value": v0},
            "external_flows": [{"date": _iso(dates[i + 1]), "value_before_flow": vals[i + 1],
                                "flow": flows[i]} for i in range(k)],
            "end": {"date": _iso(dates[-1]), "value": vals[-1]},
            "conventions": {
                "flow_sign": "positive = client contribution into the portfolio, negative = withdrawal",
                "valuation": "value_before_flow is the portfolio value on that date just before the flow",
                "xirr": "solve sum CF_i / (1 + r)^((d_i - d_0)/365) = 0 from the client's side "
                        "(initial value and contributions negative, withdrawals and final value positive)",
            },
        },
        question=("Compute the portfolio's time-weighted return over the whole period (cumulative, by "
                  "geometrically linking the sub-period returns between external flows) and its "
                  "money-weighted return as an annualised XIRR."),
        outputs=outputs, answers=answers, check=check, variants=_variants(outputs, answers, raw),
        sources=["twr answers: product of sub-period growth; check: exp of summed log returns",
                 "mwr answers: Newton XIRR; check: bisection XIRR"],
    )


# ---------------------------------------------------------------- historical VaR / ES (L2)

N_HIST = 200


def hist_var_es(losses: list[float], k: int) -> tuple[float, float]:
    """k-th largest loss and the mean of the k largest losses."""
    s = sorted(losses, reverse=True)
    return s[k - 1], sum(s[:k]) / k


def _var_by_count(losses: list[float], k: int) -> float:
    for cand in losses:
        above = sum(1 for x in losses if x > cand)
        at_or_above = sum(1 for x in losses if x >= cand)
        if above < k <= at_or_above:
            return cand
    raise ArithmeticError("no quantile")


def _build_hist_var(rng: random.Random, iid: str) -> Instance:
    value = round(rng.uniform(1, 50), 1) * 1_000_000
    dof = rng.choice((3, 4, 5, 6))
    sd = rng.uniform(0.008, 0.022)
    scale = sd / math.sqrt(dof / (dof - 2))
    rets = []
    seen = set()
    while len(rets) < N_HIST:
        z = rng.gauss(0, 1) / math.sqrt(sum(rng.gauss(0, 1) ** 2 for _ in range(dof)) / dof)
        r = round(0.0003 + scale * z, 5)
        if r not in seen:  # no ties, so the quantile is unambiguous
            seen.add(r)
            rets.append(r)
    losses = [-value * r for r in rets]
    outputs, answers, check, raw = [], {}, {}, {}
    for c, tag in ((0.95, "95"), (0.99, "99")):
        k = round(N_HIST * (1 - c))
        var, es = hist_var_es(losses, k)
        outputs += [Output(f"var_{tag}", "USD", Tolerance("relative", 1e-3),
                           f"1-day {tag}% historical VaR as a positive loss"),
                    Output(f"es_{tag}", "USD", Tolerance("relative", 1e-3),
                           f"1-day {tag}% historical expected shortfall as a positive loss")]
        answers |= {f"var_{tag}": var, f"es_{tag}": es}
        top = heapq.nlargest(k, losses)
        check |= {f"var_{tag}": _var_by_count(losses, k), f"es_{tag}": math.fsum(top) / k}
        s = sorted(losses, reverse=True)
        raw.setdefault("wrong-quantile-index", {}).update(
            {f"var_{tag}": s[k], f"es_{tag}": sum(s[:k + 1]) / (k + 1)})
        raw.setdefault("numpy-percentile-interpolated", {}).update(
            {f"var_{tag}": float(-np.percentile(np.array(rets) * value, 100 * (1 - c)))})
        if k > 1:
            raw.setdefault("es-excludes-var-observation", {}).update(
                {f"es_{tag}": sum(s[:k - 1]) / (k - 1)})
    return Instance(
        iid, AREA, 2, "equities.historical-var-es",
        instrument={"type": "equity portfolio", "currency": "USD", "value": value},
        market={"daily_returns": rets, "count": N_HIST,
                "note": "simple daily returns as decimals; P&L for a day = value × return"},
        question=(f"Using historical simulation on the {N_HIST} daily returns applied to today's "
                  "portfolio value, compute 1-day VaR and expected shortfall at 95% and 99% "
                  "confidence, as positive dollar losses. Quantile convention: with N scenarios and "
                  "k = N × (1 − confidence), VaR is the k-th largest loss (k = 10 at 95%, k = 2 at "
                  "99%) and ES is the average of the k largest losses (VaR's own observation included). "
                  "No interpolation."),
        outputs=outputs, answers=answers, check=check, variants=_variants(outputs, answers, raw),
        sources=["answers: sort losses descending, k-th and mean of top k",
                 "check: counting-based quantile and heapq top-k with fsum"],
    )


# ---------------------------------------------------------------- parametric VaR (L2)

Z = {0.95: 1.6448536269514722, 0.99: 2.3263478740408408}


def param_var(pos, vols, corr, z: float, h: int) -> float:
    m = len(pos)
    var_sum = sum(pos[i] * pos[j] * vols[i] * vols[j] * corr[i][j] for i in range(m) for j in range(m))
    return z * math.sqrt(var_sum) * math.sqrt(h)


def param_var_cholesky(pos, vols, corr, z: float, h: int) -> float:
    L = np.linalg.cholesky(np.asarray(corr, dtype=float))
    vec = L.T @ (np.array(pos) * np.array(vols))
    return z * float(np.linalg.norm(vec)) * math.sqrt(h)


def _build_param_var(rng: random.Random, iid: str) -> Instance:
    m = rng.choice((2, 3))
    names = ["AAA", "BBB", "CCC"][:m]
    pos = [round(rng.uniform(1, 20), 1) * 1_000_000 for _ in range(m)]
    vols = [round(rng.uniform(0.008, 0.03), 4) for _ in range(m)]
    while True:
        corr = np.eye(m)
        for i in range(m):
            for j in range(i + 1, m):
                corr[i, j] = corr[j, i] = round(rng.uniform(-0.2, 0.8), 2)
        if np.all(np.linalg.eigvalsh(corr) > 1e-6):
            break
    conf = rng.choice((0.95, 0.99))
    h = rng.choice((1, 10))
    z = Z[conf]
    pvar = param_var(pos, vols, corr, z, h)
    pvar_chk = param_var_cholesky(pos, vols, corr, z, h)
    standalone = sum(z * p * s * math.sqrt(h) for p, s in zip(pos, vols))
    nocorr = z * math.sqrt(sum((p * s) ** 2 for p, s in zip(pos, vols))) * math.sqrt(h)
    outputs = [Output("var", "USD", Tolerance("relative", 1e-3), f"{h}-day {int(conf * 100)}% VaR")]
    answers = {"var": pvar}
    raw = {"ignore-correlation": {"var": standalone},
           "zero-correlation": {"var": nocorr},
           "other-confidence-z": {"var": pvar / z * Z[0.99 if conf == 0.95 else 0.95]}}
    if h > 1:
        raw["no-sqrt-time-scaling"] = {"var": pvar / math.sqrt(h)}
        raw["linear-time-scaling"] = {"var": pvar * math.sqrt(h)}
    return Instance(
        iid, AREA, 2, "equities.parametric-var",
        instrument={"type": "equity portfolio", "currency": "USD",
                    "positions": [{"name": nm, "value": p} for nm, p in zip(names, pos)]},
        market={"daily_volatility": dict(zip(names, vols)),
                "correlation": {f"{names[i]}/{names[j]}": float(corr[i, j])
                                for i in range(m) for j in range(i + 1, m)},
                "assumptions": ("daily returns jointly normal with zero mean; volatilities are "
                                "standard deviations of simple daily returns; scale to h days by "
                                "sqrt(h)"),
                "z": {"95%": round(Z[0.95], 6), "99%": round(Z[0.99], 6)}},
        question=(f"Compute the {h}-day {int(conf * 100)}% parametric (variance-covariance) VaR of "
                  "the portfolio, as a positive dollar loss."),
        outputs=outputs, answers=answers, check={"var": pvar_chk},
        variants=_variants(outputs, answers, raw),
        sources=["answers: explicit double sum w_i w_j s_i s_j rho_ij",
                 "check: Cholesky factor of the correlation matrix, norm of L^T (w*s)"],
    )


# ---------------------------------------------------------------- ETF look-through (L1)

def _build_etf(rng: random.Random, iid: str) -> Instance:
    direct = round(rng.uniform(0, 3), 2) * 1_000_000
    etf_a = round(rng.uniform(1, 10), 2) * 1_000_000
    etf_b = round(rng.uniform(1, 10), 2) * 1_000_000
    other = round(rng.uniform(1, 20), 2) * 1_000_000
    wa = round(rng.uniform(0.01, 0.12), 4)   # name in ETF A
    wb = round(rng.uniform(0.0, 0.06), 4)    # name directly in ETF B
    wab = round(rng.uniform(0.05, 0.4), 4)   # ETF A held inside ETF B
    total = direct + etf_a + etf_b + other
    expo = direct + etf_a * wa + etf_b * (wb + wab * wa)
    # check: holdings matrix, exposure = x^T (I - W)^-1 e_name
    # nodes: 0=name, 1=ETF A, 2=ETF B; W[i, j] = weight of j inside i
    W = np.zeros((3, 3))
    W[1, 0] = wa
    W[2, 0] = wb
    W[2, 1] = wab
    x = np.array([direct, etf_a, etf_b])
    chk = float(x @ np.linalg.solve(np.eye(3) - W, np.eye(3)[:, 0]))
    outputs = [Output("exposure_usd", "USD", Tolerance("absolute", 1.0), "look-through exposure to XYZ"),
               Output("exposure_pct", "%", Tolerance("bp", 0.1), "look-through exposure as % of the portfolio")]
    answers = {"exposure_usd": expo, "exposure_pct": 100 * expo / total}
    check = {"exposure_usd": chk, "exposure_pct": 100 * chk / total}
    no_nest = direct + etf_a * wa + etf_b * wb
    raw = {"direct-only": {"exposure_usd": direct, "exposure_pct": 100 * direct / total},
           "ignore-nested-etf": {"exposure_usd": no_nest, "exposure_pct": 100 * no_nest / total}}
    return Instance(
        iid, AREA, 1, "equities.etf-look-through",
        instrument={"type": "multi-asset portfolio", "currency": "USD",
                    "holdings": [{"name": "XYZ common stock", "market_value": direct},
                                 {"name": "ETF A", "market_value": etf_a},
                                 {"name": "ETF B", "market_value": etf_b},
                                 {"name": "other assets (no XYZ, no ETFs)", "market_value": other}]},
        market={"etf_holdings_weights": {
            "ETF A": {"XYZ common stock": wa, "note": "rest is other stocks"},
            "ETF B": {"XYZ common stock": wb, "ETF A": wab, "note": "rest is other stocks"}},
            "weights": "fractions of each ETF's net assets, as of today"},
        question=("Compute the portfolio's total look-through exposure to XYZ common stock (direct, "
                  "through each ETF, and through ETFs held inside ETFs) in dollars and as a percentage "
                  "of the portfolio's total market value."),
        outputs=outputs, answers=answers, check=check, variants=_variants(outputs, answers, raw),
        sources=["answers: explicit path sum", "check: (I - W)^-1 holdings-matrix solve"],
    )


for _name, _lvl, _build, _desc in (
    ("price-vs-total-return", 1, _build_total_return, "price vs total return, reinvest at ex-date"),
    ("etf-look-through", 1, _build_etf, "look-through exposure with a nested ETF"),
    ("split-dividend-adjustment", 2, _build_adjustment, "CRSP-style backward adjustment"),
    ("twr-vs-mwr", 2, _build_twr_mwr, "time-weighted vs money-weighted return"),
    ("historical-var-es", 2, _build_hist_var, "historical VaR and ES at 95/99"),
    ("parametric-var", 2, _build_param_var, "variance-covariance VaR"),
    ("total-return-implied-ex-date", 3, _build_total_return_implied, "ex-date implied by US rules"),
    ("messy-total-return", 4, _build_messy_total_return, "clean a vendor table, then total return"),
):
    register(Template(f"{AREA}.{_name}", AREA, _lvl, _build, _desc))
