"""QuantLib American option engine: `FdBlackScholesVanillaEngine` (Douglas scheme) with the
Escrowed cash-dividend model, on a `ql.ZeroCurve` built from the shared zero rates.

QuantLib computes its own times (Actual365Fixed), its own dividend PVs and its own delta and
gamma from the grid, extrapolated in time over two runs (`_value`); vega and DV01 bump and
reprice; implied vol uses `ql.Brent` on this
engine's own price. Same signatures as `engine_crr`.
"""
from __future__ import annotations

import math
from datetime import date

import QuantLib as ql

from valuation_bench.american.inputs import (
    DV01_SHIFT,
    IV_BRACKET,
    IV_GUESS_STEP,
    IV_XTOL,
    VEGA_H,
    VOL_POINT,
    Dividend,
    Greeks,
    OptionSpec,
    ZeroCurve,
)

NAME = "quantlib_fd"
DESCRIPTION = "QuantLib FdBlackScholesVanillaEngine, Douglas, Escrowed cash dividends"
T_MIN = 400  # the first run's time steps: whole steps a day, at least this many
X_GRID = 2000
DAMPING = 2  # implicit Euler steps at expiry (Rannacher): stops Crank-Nicolson gamma ringing
COARSE = (100, 200)  # (time, space) grid for implied vol's starting guess only
_DC = ql.Actual365Fixed()


def grid(opt: OptionSpec, val: date) -> tuple[int, int]:
    """(time steps M of the first run, space points): a whole number of steps a day, so every
    dividend stopping time is a grid time and the time error is smooth in M."""
    days = (opt.expiry - val).days
    if days <= 0:
        raise ValueError(f"expiry {opt.expiry} is not after {val}")
    return days * math.ceil(T_MIN / days), X_GRID


def _qd(d: date) -> ql.Date:
    return ql.Date(d.day, d.month, d.year)


def _option(opt: OptionSpec, spot: float, vol: float, curve: ZeroCurve, divs: list[Dividend],
            q: float, t_grid: int, x_grid: int) -> ql.VanillaOption:
    if vol <= 0:
        raise ValueError(f"vol must be positive, got {vol}")
    val = _qd(curve.val)
    ql.Settings.instance().evaluationDate = val
    rts = ql.YieldTermStructureHandle(
        ql.ZeroCurve([_qd(d) for d in curve.dates], list(curve.rates), _DC, ql.NullCalendar(),
                     ql.Linear(), ql.Continuous))
    qts = ql.YieldTermStructureHandle(ql.FlatForward(val, q, _DC, ql.Continuous))
    vts = ql.BlackVolTermStructureHandle(ql.BlackConstantVol(val, ql.NullCalendar(), vol, _DC))
    process = ql.BlackScholesMertonProcess(ql.QuoteHandle(ql.SimpleQuote(spot)), qts, rts, vts)
    dividends = ql.DividendVector([_qd(x.ex_date) for x in divs], [x.amount for x in divs])
    engine = ql.FdBlackScholesVanillaEngine(
        process, dividends, t_grid, x_grid, DAMPING, ql.FdmSchemeDesc.Douglas(), False,
        -ql.nullDouble(), ql.FdBlackScholesVanillaEngine.Escrowed)
    kind = ql.Option.Call if opt.right == "call" else ql.Option.Put
    option = ql.VanillaOption(ql.PlainVanillaPayoff(kind, opt.strike),
                              ql.AmericanExercise(val, _qd(opt.expiry)))
    option.setPricingEngine(engine)
    return option


def _value(opt: OptionSpec, spot: float, vol: float, curve: ZeroCurve, divs: list[Dividend],
           q: float) -> tuple[float, float, float]:
    """(price, delta, gamma): Richardson in time, 2 V(2M) - V(M), over two FD runs with M and
    2M time steps on the same space grid. Early exercise makes the FD time error first order
    (it halves as the steps double); the extrapolation removes it."""
    m, x = grid(opt, curve.val)
    runs = []
    for t_grid in (m, 2 * m):
        o = _option(opt, spot, vol, curve, divs, q, t_grid, x)
        runs.append((o.NPV(), o.delta(), o.gamma()))
    return tuple(2 * b - a for a, b in zip(*runs))


def price(opt: OptionSpec, spot: float, vol: float, curve: ZeroCurve, divs: list[Dividend],
          q: float = 0.0) -> float:
    """American option value per share; `divs` are the dividends in the option's life."""
    return _value(opt, spot, vol, curve, divs, q)[0]


def greeks(opt: OptionSpec, spot: float, vol: float, curve: ZeroCurve, divs: list[Dividend],
           q: float = 0.0) -> Greeks:
    p, delta, gamma = _value(opt, spot, vol, curve, divs, q)
    up = price(opt, spot, vol + VEGA_H, curve, divs, q)
    dn = price(opt, spot, vol - VEGA_H, curve, divs, q)
    vega = (up - dn) / (2 * VEGA_H) * VOL_POINT
    # every node shifts, the t=0 one too: the same curve.shifted the CRR engine uses
    dv01 = price(opt, spot, vol, curve.shifted(DV01_SHIFT), divs, q) - p
    return Greeks(p, delta, gamma, vega, dv01)


def implied_vol(opt: OptionSpec, spot: float, market_price: float, curve: ZeroCurve,
                divs: list[Dividend], q: float = 0.0) -> float:
    """The vol at which this engine's own price equals `market_price` (ql.Brent).

    A solve on a coarse grid gives the starting guess; the answer is the root on the full grid.
    """
    lo, hi = IV_BRACKET
    coarse = lambda v: _option(opt, spot, v, curve, divs, q, *COARSE).NPV() - market_price  # noqa: E731
    f = lambda v: price(opt, spot, v, curve, divs, q) - market_price  # noqa: E731
    clo, chi = coarse(lo), coarse(hi)
    if clo > 0 or chi < 0:
        raise ValueError(f"market price {market_price} is outside this engine's prices "
                         f"{clo + market_price:.6f}..{chi + market_price:.6f} for vol {lo}..{hi}")
    solver = ql.Brent()
    solver.setMaxEvaluations(200)
    guess = solver.solve(coarse, 1e-6, (lo + hi) / 2, lo, hi)
    solver = ql.Brent()
    solver.setMaxEvaluations(200)
    solver.setLowerBound(lo)
    solver.setUpperBound(hi)
    return solver.solve(f, IV_XTOL, guess, IV_GUESS_STEP)


def describe() -> str:
    return (f"{DESCRIPTION}; Richardson in time over M and 2M steps (M whole steps a day, at "
            f"least {T_MIN}), {DAMPING} damping steps, {X_GRID} space points; "
            f"QuantLib {ql.__version__}")
