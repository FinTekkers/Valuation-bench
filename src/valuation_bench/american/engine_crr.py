"""The bench's own American option engine: a numpy Cox-Ross-Rubinstein tree with a
Black-Scholes last step and Richardson extrapolation, 2 P(2N) - P(N) (Broadie-Detemple BBSR;
the Black-Scholes last step is allowed by the 25 Dec ruling, so tree gamma is stable).

Imports nothing from QuantLib. Escrowed cash dividends: the tree runs on S* = S - PV(divs);
early exercise at time t pays off on S* + PV at t of the dividends with ex-date time >= t
(up to and including expiry, as QuantLib's escrowed exercise does). Ex-dates fall on nodes,
and on an ex-date layer the exercise max is cell-averaged (`_smooth_max`) so greeks do not
oscillate with the step count.
Each step discounts at its own forward rate from the zero curve. Delta and gamma come from a
tree extended two steps before t=0, so t=0 has three nodes; vega and DV01 bump and reprice.
"""
from __future__ import annotations

import math
from datetime import date

import numpy as np

from valuation_bench.american.inputs import (
    DV01_SHIFT,
    IV_BRACKET,
    IV_XTOL,
    VEGA_H,
    VOL_POINT,
    Dividend,
    Greeks,
    OptionSpec,
    ZeroCurve,
    brent,
    year_frac,
)

NAME = "crr_richardson"
DESCRIPTION = "numpy CRR tree, Black-Scholes last step, Richardson 2 P(2N) - P(N)"
N_MIN = 1000  # P(N) takes at least this many steps; Richardson adds P(2N)


def _ncdf(x: np.ndarray) -> np.ndarray:
    return 0.5 * (1.0 + _erf(x / math.sqrt(2.0)))


_erf = np.vectorize(math.erf, otypes=[float])


def _bs(right: str, s: np.ndarray, k: float, tau: float, r: float, q: float,
        vol: float) -> np.ndarray:
    """European Black-Scholes on spot s over tau with flat r and q (the tree's last step)."""
    dfr, dfq = math.exp(-r * tau), math.exp(-q * tau)
    if k <= 0:  # only a call's effective strike K - D can be: the payoff is linear
        return s * dfq - k * dfr
    sd = vol * math.sqrt(tau)
    d1 = (np.log(s / k) + (r - q + 0.5 * vol * vol) * tau) / sd
    d2 = d1 - sd
    if right == "call":
        return s * dfq * _ncdf(d1) - k * dfr * _ncdf(d2)
    return k * dfr * _ncdf(-d2) - s * dfq * _ncdf(-d1)


def _mean_pos(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Mean of max(l, 0) over an interval where l runs linearly from a to b: the difference of
    the antiderivative max(x, 0)^2 / 2 over b - a (max(a, 0) where a == b)."""
    pa, pb = np.maximum(a, 0.0), np.maximum(b, 0.0)
    d = b - a
    flat = np.abs(d) < 1e-14
    return np.where(flat, np.maximum((a + b) / 2, 0.0),
                    (pb * pb - pa * pa) / (2 * np.where(flat, 1.0, d)))


def _mean_pos1(a: float, b: float) -> float:
    """_mean_pos for two floats."""
    if abs(b - a) < 1e-14:
        return max((a + b) / 2, 0.0)
    pa, pb = max(a, 0.0), max(b, 0.0)
    return (pb * pb - pa * pa) / (2 * (b - a))


def _cell_max(cont: np.ndarray, g: np.ndarray) -> np.ndarray:
    """cont + the mean over each inner node's cell of max(g, 0), g linear between nodes."""
    gl, gm, gr = g[:-2], g[1:-1], g[2:]
    return cont[1:-1] + 0.5 * (_mean_pos((gm + gl) / 2, gm) + _mean_pos(gm, (gm + gr) / 2))


SMOOTH_WINDOW = 4  # nodes each side of an exercise switch that take the cell mean


def _smooth_max(cont: np.ndarray, ex: np.ndarray, full: bool) -> np.ndarray:
    """max(cont, ex), with each node near an exercise switch taking the mean of the max over
    its cell (cont and ex linear between nodes), so node values move smoothly as the switch
    crosses them and tree greeks do not oscillate with the step count. The O(dt) bias this
    adds is smooth, so Richardson removes it.

    Away from a switch the cell mean equals the plain max (no exercise: both 0; exercise at
    this step and the next: ex - cont is linear in spot), so only a window around each switch
    is smoothed. On an ex-date layer (`full`) a call exercised there is not exercised a step
    later, so the whole layer is smoothed. The two end nodes keep the plain max."""
    v = np.maximum(cont, ex)
    g = ex - cont
    if full:
        v[1:-1] = _cell_max(cont, g)
        return v
    pos = g > 0
    switch = np.flatnonzero(pos[1:] != pos[:-1])
    if not switch.size:
        return v
    lo = max(1, int(switch[0]) - SMOOTH_WINDOW)
    hi = min(len(g) - 1, int(switch[-1]) + SMOOTH_WINDOW + 2)
    if hi - lo > 64:  # several switches far apart: vectorised
        v[lo:hi] = _cell_max(cont[lo - 1:hi + 1], g[lo - 1:hi + 1])
        return v
    gs, cs = g[lo - 1:hi + 1].tolist(), cont[lo - 1:hi + 1].tolist()
    v[lo:hi] = [cs[j] + 0.5 * (_mean_pos1((gs[j] + gs[j - 1]) / 2, gs[j])
                               + _mean_pos1(gs[j], (gs[j] + gs[j + 1]) / 2))
                for j in range(1, hi - lo + 1)]
    return v


def steps(opt: OptionSpec, val: date) -> int:
    """P(N)'s step count: a whole number of steps a day (so every ex-date is a node), at
    least N_MIN steps."""
    days = (opt.expiry - val).days
    if days <= 0:
        raise ValueError(f"expiry {opt.expiry} is not after {val}")
    return days * math.ceil(N_MIN / days)


def _tree(opt: OptionSpec, spot: float, vol: float, curve: ZeroCurve, divs: list[Dividend],
          q: float, n: int) -> tuple[float, float, float]:
    """(price, delta, gamma) from an n-step tree from t=0 to expiry."""
    if vol <= 0:
        raise ValueError(f"vol must be positive, got {vol}")
    T = year_frac(curve.val, opt.expiry)
    dt = T / n
    t = np.arange(n + 1) * dt
    df = curve.df(t)
    t_div = np.array([year_frac(curve.val, d.ex_date) for d in divs])
    amt = np.array([d.amount for d in divs])
    if divs and not (np.all(t_div > 0) and np.all(t_div <= T + 1e-12)):
        raise ValueError("dividends must be in the option's life (inputs.dividends_in_life)")
    div_pv0 = amt * curve.df(t_div) * np.exp(q * t_div) if divs else np.zeros(0)
    s_star = spot - float(div_pv0.sum())
    if s_star <= 0:
        raise ValueError("spot minus the PV of dividends is not positive")
    # PV at each t_i of the dividends with ex-date time >= t_i (cum-dividend at the ex-date)
    pv_left = np.zeros(n + 1)
    ex_layer = np.zeros(n + 1, dtype=bool)
    if divs:
        left = t_div[None, :] >= t[:, None] - 1e-12
        pv_left = (left * div_pv0[None, :]).sum(axis=1) * np.exp(-q * t) / df
        idx = np.rint(t_div / dt).astype(int)
        ex_layer[idx[np.abs(idx * dt - t_div) < 1e-9]] = True

    u = math.exp(vol * math.sqrt(dt))
    d = 1.0 / u
    disc = df[1:] / df[:-1]  # one step at each step's forward rate
    p = (np.exp(-q * dt) / disc - d) / (u - d)
    if np.any((p <= 0) | (p >= 1)):
        raise ValueError("tree probabilities out of (0, 1): too few steps for these rates")
    sign = 1.0 if opt.right == "call" else -1.0
    k = opt.strike
    # layer i (time t_i) has i + 3 nodes S* u^(2j - i - 2), j = 0..i+2: the tree is extended
    # two steps before t=0, so t=0 has three nodes for delta and gamma
    pw = s_star * u ** np.arange(-(n + 1), n + 2, dtype=float)

    def nodes(i: int) -> np.ndarray:
        return pw[n - 1 - i: n + 4 + i: 2]

    def step(i: int, cont: np.ndarray) -> np.ndarray:
        ex = np.maximum(sign * (nodes(i) + pv_left[i] - k), 0.0)
        return _smooth_max(cont, ex, bool(ex_layer[i]))

    # last step: European Black-Scholes from t_{n-1} to T at that step's forward rate. An
    # ex-date on expiry is cum at the instant before: the payoff is max(payoff(S*_T),
    # payoff(S*_T + D_T)), a call struck at K - D_T and a put struck at K.
    r_last = -math.log(disc[n - 1]) / dt
    k_last = k - pv_left[n] if opt.right == "call" else k
    v = step(n - 1, _bs(opt.right, nodes(n - 1), k_last, dt, r_last, q, vol))
    for i in range(n - 2, -1, -1):
        v = step(i, disc[i] * (p[i] * v[1:] + (1.0 - p[i]) * v[:-1]))
    s0 = nodes(0)  # S* u^-2, S*, S* u^2
    d_up = (v[2] - v[1]) / (s0[2] - s0[1])
    d_dn = (v[1] - v[0]) / (s0[1] - s0[0])
    delta = (v[2] - v[0]) / (s0[2] - s0[0])
    gamma = (d_up - d_dn) / ((s0[2] - s0[0]) / 2)
    return float(v[1]), float(delta), float(gamma)


def _richardson(opt, spot, vol, curve, divs, q) -> tuple[float, float, float]:
    n = steps(opt, curve.val)
    a = _tree(opt, spot, vol, curve, divs, q, n)
    b = _tree(opt, spot, vol, curve, divs, q, 2 * n)
    return tuple(2 * y - x for x, y in zip(a, b))


def price(opt: OptionSpec, spot: float, vol: float, curve: ZeroCurve, divs: list[Dividend],
          q: float = 0.0) -> float:
    """American option value per share. `divs` are the dividends in the option's life
    (inputs.dividends_in_life); `q` is a continuous yield, used only by the anchor cases."""
    return _richardson(opt, spot, vol, curve, divs, q)[0]


def greeks(opt: OptionSpec, spot: float, vol: float, curve: ZeroCurve, divs: list[Dividend],
           q: float = 0.0) -> Greeks:
    p, delta, gamma = _richardson(opt, spot, vol, curve, divs, q)
    up = price(opt, spot, vol + VEGA_H, curve, divs, q)
    dn = price(opt, spot, vol - VEGA_H, curve, divs, q)
    vega = (up - dn) / (2 * VEGA_H) * VOL_POINT
    dv01 = price(opt, spot, vol, curve.shifted(DV01_SHIFT), divs, q) - p
    return Greeks(p, delta, gamma, vega, dv01)


def implied_vol(opt: OptionSpec, spot: float, market_price: float, curve: ZeroCurve,
                divs: list[Dividend], q: float = 0.0) -> float:
    """The vol at which this engine's own price equals `market_price` (inputs.brent)."""
    lo, hi = IV_BRACKET
    f = lambda v: price(opt, spot, v, curve, divs, q) - market_price  # noqa: E731
    flo, fhi = f(lo), f(hi)
    if flo > 0 or fhi < 0:
        raise ValueError(f"market price {market_price} is outside this engine's prices "
                         f"{flo + market_price:.6f}..{fhi + market_price:.6f} for vol {lo}..{hi}")
    return brent(f, lo, hi, xtol=IV_XTOL)


def describe() -> str:  # for the book's sources list
    return f"{DESCRIPTION}; N = whole steps a day, at least {N_MIN}; smoothed max on ex-date layers"
