"""Options: Black-Scholes-Merton European options on a stock with a continuous dividend yield.

Every answer is computed twice:

* ``answers`` from our own closed-form BSM (``bsm_price``/``bsm_greeks``, Newton implied vol),
* ``check`` from QuantLib: ``AnalyticEuropeanEngine`` on a ``BlackScholesMertonProcess`` built
  from dates, flat curves and a constant vol surface (price, greeks, ``impliedVolatility``), or
  ``BlackCalculator`` for multi-leg strategies, and QuantLib curve/``InterestRate`` objects for
  discounting and rate conversion.

Time to expiry is ACT/365F (calendar days / 365) throughout and is stated in each task. Rates
and dividend yields are continuously compounded unless the task says otherwise. Greeks are
quoted per market convention and stated in each output: vega per 1 vol point (0.01), theta per
calendar day (annual theta / 365), rho per 1% (0.01) change in the risk-free rate.

``options.money-market-rate`` (level 3) gives the risk-free rate as a simple ACT/360 money-market
deposit quote for the option's tenor; it must be converted to a continuously compounded ACT/365F
rate (r_c = ln(1 + r_mm * days/360) / (days/365)) before pricing.

Templates
---------
1 ``options.bsm-price``        European call or put price with dividend yield
1 ``options.put-call-parity``  parity residual from quoted call and put prices
2 ``options.bsm-greeks``       delta, gamma, vega, theta, rho
2 ``options.implied-vol``      implied volatility from a price
2 ``options.strategy-value``   vertical spread or straddle value and delta
3 ``options.money-market-rate`` price when the rate is a simple ACT/360 deposit quote
"""
from __future__ import annotations

import datetime as dt
import math
import random

import QuantLib as ql

from ..core import Instance, Output, Template, Tolerance, register

AREA = "options"
PRICE_TOL = Tolerance("absolute", 0.005)
GREEK_TOL = Tolerance("relative", 1e-3)


# ---------------------------------------------------------------- our closed form

def _ncdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2))


def _npdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2 * math.pi)


def _d1d2(S, K, T, r, q, vol):
    d1 = (math.log(S / K) + (r - q + 0.5 * vol * vol) * T) / (vol * math.sqrt(T))
    return d1, d1 - vol * math.sqrt(T)


def bsm_price(S: float, K: float, T: float, r: float, q: float, vol: float, cp: str) -> float:
    d1, d2 = _d1d2(S, K, T, r, q, vol)
    if cp == "call":
        return S * math.exp(-q * T) * _ncdf(d1) - K * math.exp(-r * T) * _ncdf(d2)
    return K * math.exp(-r * T) * _ncdf(-d2) - S * math.exp(-q * T) * _ncdf(-d1)


def bsm_greeks(S, K, T, r, q, vol, cp) -> dict[str, float]:
    """Raw greeks: vega per 1.00 vol, theta per year, rho per 1.00 rate."""
    d1, d2 = _d1d2(S, K, T, r, q, vol)
    eq, er = math.exp(-q * T), math.exp(-r * T)
    gamma = eq * _npdf(d1) / (S * vol * math.sqrt(T))
    vega = S * eq * _npdf(d1) * math.sqrt(T)
    common = -S * eq * _npdf(d1) * vol / (2 * math.sqrt(T))
    if cp == "call":
        delta = eq * _ncdf(d1)
        theta = common + q * S * eq * _ncdf(d1) - r * K * er * _ncdf(d2)
        rho = K * T * er * _ncdf(d2)
    else:
        delta = -eq * _ncdf(-d1)
        theta = common - q * S * eq * _ncdf(-d1) + r * K * er * _ncdf(-d2)
        rho = -K * T * er * _ncdf(-d2)
    return {"delta": delta, "gamma": gamma, "vega": vega, "theta": theta, "rho": rho}


def implied_vol_newton(price, S, K, T, r, q, cp, guess: float = 0.3) -> float:
    vol = guess
    for _ in range(100):
        diff = bsm_price(S, K, T, r, q, vol, cp) - price
        vega = bsm_greeks(S, K, T, r, q, vol, cp)["vega"]
        if vega < 1e-10:
            break
        step = diff / vega
        vol = min(max(vol - step, 1e-4), 5.0)
        if abs(step) < 1e-12:
            return vol
    raise ArithmeticError("implied vol did not converge")


# ---------------------------------------------------------------- QuantLib

def _qd(d: dt.date) -> ql.Date:
    return ql.Date(d.day, d.month, d.year)


def ql_option(S, K, val: dt.date, exp: dt.date, r, q, vol, cp, rate_curve=None):
    """A QuantLib European option and its process. `rate_curve` overrides the flat r curve."""
    today = _qd(val)
    ql.Settings.instance().evaluationDate = today
    dc = ql.Actual365Fixed()
    spot = ql.QuoteHandle(ql.SimpleQuote(S))
    rts = rate_curve or ql.FlatForward(today, r, dc, ql.Continuous)
    qts = ql.FlatForward(today, q, dc, ql.Continuous)
    vts = ql.BlackConstantVol(today, ql.NullCalendar(), vol, dc)
    proc = ql.BlackScholesMertonProcess(spot, ql.YieldTermStructureHandle(qts),
                                        ql.YieldTermStructureHandle(rts),
                                        ql.BlackVolTermStructureHandle(vts))
    typ = ql.Option.Call if cp == "call" else ql.Option.Put
    opt = ql.EuropeanOption(ql.PlainVanillaPayoff(typ, K), ql.EuropeanExercise(_qd(exp)))
    opt.setPricingEngine(ql.AnalyticEuropeanEngine(proc))
    return opt, proc


def ql_black(S, K, T, r, q, vol, cp) -> ql.BlackCalculator:
    """BlackCalculator on the forward: F = S e^{(r-q)T}, stdev = vol sqrt(T), discount e^{-rT}."""
    typ = ql.Option.Call if cp == "call" else ql.Option.Put
    fwd = S * math.exp((r - q) * T)
    return ql.BlackCalculator(ql.PlainVanillaPayoff(typ, K), fwd, vol * math.sqrt(T), math.exp(-r * T))


# ---------------------------------------------------------------- shared draws

def _variants(outputs: list[Output], answers: dict, raw: dict[str, dict]) -> dict[str, dict]:
    """Keep only variant outputs that differ from the answer by more than the tolerance."""
    out: dict[str, dict] = {}
    for vname, vals in raw.items():
        keep = {}
        for o in outputs:
            if o.name in vals and vals[o.name] is not None:
                v, a = vals[o.name], answers[o.name]
                if abs(v - a) > o.tolerance.allowance(a, o.unit):
                    keep[o.name] = v
        if keep:
            out[vname] = keep
    return out


def _draw(rng: random.Random, min_days: int = 14, max_days: int = 730) -> dict:
    S = round(rng.uniform(20, 500), 2)
    step = 0.5 if S < 50 else (1.0 if S < 200 else 5.0)
    K = round(S * rng.uniform(0.8, 1.2) / step) * step
    val = dt.date(rng.randint(2025, 2033), rng.randint(1, 12), rng.randint(1, 28))
    days = rng.randint(min_days, max_days)
    return {
        "S": S, "K": K, "val": val, "exp": val + dt.timedelta(days=days), "days": days,
        "T": days / 365.0,
        "r": round(rng.uniform(0.005, 0.08), 4),
        "q": round(rng.uniform(0.005, 0.04), 4),
        "vol": round(rng.uniform(0.12, 0.6), 4),
        "cp": rng.choice(("call", "put")),
    }


def _other(cp: str) -> str:
    return "put" if cp == "call" else "call"


def _instrument(d: dict, cp: str | None = None) -> dict:
    return {"type": f"European {cp or d['cp']} option", "underlying": "XYZ common stock",
            "strike": d["K"], "expiry": d["exp"].isoformat(), "exercise": "European",
            "value_unit": "per one share of underlying"}


def _market(d: dict, with_vol: bool = True, with_rate: bool = True) -> dict:
    m = {"valuation_date": d["val"].isoformat(), "spot": d["S"],
         "dividend_yield": {"value_pct": round(100 * d["q"], 2), "compounding": "continuous"},
         "time_to_expiry": f"ACT/365F: calendar days from valuation date to expiry / 365 "
                           f"({d['days']} days)"}
    if with_rate:
        m["risk_free_rate"] = {"value_pct": round(100 * d["r"], 2), "compounding": "continuous"}
    if with_vol:
        m["volatility_pct"] = round(100 * d["vol"], 2)
    return m


def _args(d, **kw):
    a = {k: d[k] for k in ("S", "K", "T", "r", "q", "vol", "cp")}
    a.update(kw)
    return a


# ---------------------------------------------------------------- price (L1)

def _build_price(rng: random.Random, iid: str) -> Instance:
    d = _draw(rng)
    a = _args(d)
    opt, _ = ql_option(d["S"], d["K"], d["val"], d["exp"], d["r"], d["q"], d["vol"], d["cp"])
    outputs = [Output("price", "USD", PRICE_TOL, f"BSM value of the {d['cp']} per share")]
    answers = {"price": bsm_price(**a)}
    raw = {"no-dividend-adjustment": {"price": bsm_price(**_args(d, q=0.0))},
           "call-put-swap": {"price": bsm_price(**_args(d, cp=_other(d["cp"])))}}
    return Instance(
        iid, AREA, 1, "options.bsm-price", _instrument(d), _market(d),
        question=(f"Price the European {d['cp']} with the Black-Scholes-Merton model (continuous "
                  "dividend yield)."),
        outputs=outputs, answers=answers, check={"price": opt.NPV()},
        variants=_variants(outputs, answers, raw),
        sources=["answers: closed-form BSM", "check: QuantLib AnalyticEuropeanEngine"],
    )


# ---------------------------------------------------------------- greeks (L2)

def _greek_outputs():
    return [
        Output("delta", "per 1 USD spot move", GREEK_TOL, "dV/dS"),
        Output("gamma", "delta change per 1 USD spot move", GREEK_TOL, "d2V/dS2"),
        Output("vega", "USD per 1 vol point", GREEK_TOL, "change in value for +1 vol point (0.01)"),
        Output("theta", "USD per calendar day", GREEK_TOL,
               "time decay per calendar day (annual theta / 365); negative means value falls"),
        Output("rho", "USD per 1% rate", GREEK_TOL, "change in value for +1% (0.01) in the risk-free rate"),
    ]


def _quoted(g: dict) -> dict:
    return {"delta": g["delta"], "gamma": g["gamma"], "vega": g["vega"] / 100,
            "theta": g["theta"] / 365, "rho": g["rho"] / 100}


def _build_greeks(rng: random.Random, iid: str) -> Instance:
    d = _draw(rng, 30, 730)
    g = bsm_greeks(**_args(d))
    opt, _ = ql_option(d["S"], d["K"], d["val"], d["exp"], d["r"], d["q"], d["vol"], d["cp"])
    outputs = _greek_outputs()
    answers = _quoted(g)
    check = {"delta": opt.delta(), "gamma": opt.gamma(), "vega": opt.vega() / 100,
             "theta": opt.thetaPerDay(), "rho": opt.rho() / 100}
    nod = _quoted(bsm_greeks(**_args(d, q=0.0)))
    raw = {
        "vega-per-1.00": {"vega": g["vega"]},
        "theta-per-year": {"theta": g["theta"]},
        "theta-per-trading-day": {"theta": g["theta"] / 252},
        "rho-per-1.00": {"rho": g["rho"]},
        "no-dividend-adjustment": nod,
        "call-put-swap": _quoted(bsm_greeks(**_args(d, cp=_other(d["cp"])))),
    }
    return Instance(
        iid, AREA, 2, "options.bsm-greeks", _instrument(d), _market(d),
        question=(f"Compute the Black-Scholes-Merton greeks of the European {d['cp']} (continuous "
                  "dividend yield): delta, gamma, vega per 1 vol point, theta per calendar day "
                  "(annual theta divided by 365) and rho per 1% change in the risk-free rate."),
        outputs=outputs, answers=answers, check=check, variants=_variants(outputs, answers, raw),
        sources=["answers: closed-form BSM greeks", "check: QuantLib AnalyticEuropeanEngine greeks"],
    )


# ---------------------------------------------------------------- implied vol (L2)

def _build_iv(rng: random.Random, iid: str) -> Instance:
    d = _draw(rng, 30, 730)
    true_price = bsm_price(**_args(d))
    price = round(true_price, 2)
    if price < 0.5:  # too little time value to pin the vol down from a 2 dp quote
        price = round(bsm_price(**_args(d, K=d["S"])), 2)
        d["K"] = d["S"]
    a = {k: d[k] for k in ("S", "K", "T", "r", "q", "cp")}
    iv = implied_vol_newton(price, **a)
    opt, proc = ql_option(d["S"], d["K"], d["val"], d["exp"], d["r"], d["q"], 0.2, d["cp"])
    iv_ql = opt.impliedVolatility(price, proc, 1e-10, 1000, 1e-4, 5.0)
    outputs = [Output("implied_vol", "%", Tolerance("absolute", 0.01),
                      "Black-Scholes-Merton implied volatility, annualised, in percent")]
    answers = {"implied_vol": 100 * iv}
    raw: dict[str, dict] = {}
    for name, kw in (("no-dividend-adjustment", {"q": 0.0}), ("call-put-swap", {"cp": _other(d["cp"])})):
        try:
            raw[name] = {"implied_vol": 100 * implied_vol_newton(price, **(a | kw))}
        except (ArithmeticError, ValueError):
            pass
    m = _market(d, with_vol=False)
    m["option_price"] = price
    return Instance(
        iid, AREA, 2, "options.implied-vol", _instrument(d), m,
        question=(f"The European {d['cp']} trades at {price:.2f}. Find the Black-Scholes-Merton "
                  "implied volatility (continuous dividend yield)."),
        outputs=outputs, answers=answers, check={"implied_vol": 100 * iv_ql},
        variants=_variants(outputs, answers, raw),
        sources=["answers: Newton on closed-form BSM",
                 "check: QuantLib VanillaOption.impliedVolatility (Brent)"],
    )


# ---------------------------------------------------------------- put-call parity (L1)

def parity_residual(C, P, S, K, T, r, q) -> float:
    return C - P - (S * math.exp(-q * T) - K * math.exp(-r * T))


def _build_parity(rng: random.Random, iid: str) -> Instance:
    d = _draw(rng)
    C = round(bsm_price(**_args(d, cp="call")), 2)
    P = round(bsm_price(**_args(d, cp="put")), 2)
    if rng.random() < 0.7:  # a stale or off-market quote on one side
        bump = round(rng.choice((-1, 1)) * rng.uniform(0.05, 0.6), 2)
        if rng.random() < 0.5:
            C = max(0.01, round(C + bump, 2))
        else:
            P = max(0.01, round(P + bump, 2))
    S, K, T, r, q = d["S"], d["K"], d["T"], d["r"], d["q"]
    res = parity_residual(C, P, S, K, T, r, q)
    today = _qd(d["val"])
    ql.Settings.instance().evaluationDate = today
    dc = ql.Actual365Fixed()
    df_r = ql.FlatForward(today, r, dc, ql.Continuous).discount(_qd(d["exp"]))
    df_q = ql.FlatForward(today, q, dc, ql.Continuous).discount(_qd(d["exp"]))
    chk = (C + K * df_r) - (P + S * df_q)
    outputs = [Output("parity_residual", "USD", PRICE_TOL,
                      "C - P - (S e^{-qT} - K e^{-rT}); zero when parity holds")]
    answers = {"parity_residual": res}
    raw = {"no-dividend-adjustment": {"parity_residual": C - P - (S - K * math.exp(-r * T))},
           "sign-flipped": {"parity_residual": -res},
           "simple-discounting": {"parity_residual": C - P - (S * math.exp(-q * T) - K / (1 + r * T))}}
    m = _market(d, with_vol=False)
    m["quotes"] = {"call": C, "put": P}
    inst = _instrument(d, "call and put")
    inst["type"] = "European call and European put, same strike and expiry"
    return Instance(
        iid, AREA, 1, "options.put-call-parity", inst, m,
        question=("Using put-call parity for European options on a stock with a continuous dividend "
                  "yield, compute the parity residual C - P - (S e^{-qT} - K e^{-rT}) from the "
                  "quoted call and put prices."),
        outputs=outputs, answers=answers, check={"parity_residual": chk},
        variants=_variants(outputs, answers, raw),
        sources=["answers: closed form with math.exp",
                 "check: QuantLib FlatForward discount factors, rearranged C + K·DF_r − P − S·DF_q"],
    )


# ---------------------------------------------------------------- strategy (L2)

def _build_strategy(rng: random.Random, iid: str) -> Instance:
    d = _draw(rng, 30, 400)
    kind = rng.choice(("bull call spread", "bear put spread", "long straddle"))
    step = 0.5 if d["S"] < 50 else (1.0 if d["S"] < 200 else 5.0)
    if kind == "long straddle":
        legs = [("call", d["K"], 1), ("put", d["K"], 1)]
    else:
        k1 = round(d["S"] * rng.uniform(0.85, 0.98) / step) * step
        k2 = k1 + step * rng.randint(2, 8)
        legs = ([("call", k1, 1), ("call", k2, -1)] if kind == "bull call spread"
                else [("put", k2, 1), ("put", k1, -1)])

    def value(q=None, swap=False):
        tot = dlt = 0.0
        for cp, k, n in legs:
            cpx = _other(cp) if swap else cp
            a = _args(d, K=k, cp=cpx, q=d["q"] if q is None else q)
            tot += n * bsm_price(**a)
            dlt += n * bsm_greeks(**a)["delta"]
        return {"value": tot, "delta": dlt}

    answers = value()
    tot = dlt = 0.0
    for cp, k, n in legs:
        bc = ql_black(d["S"], k, d["T"], d["r"], d["q"], d["vol"], cp)
        tot += n * bc.value()
        dlt += n * bc.delta(d["S"])
    outputs = [Output("value", "USD", PRICE_TOL, "net value of the strategy per share (long = +)"),
               Output("delta", "per 1 USD spot move", Tolerance("absolute", 1e-3),
                      "net delta of the strategy per share")]
    raw = {"no-dividend-adjustment": value(q=0.0), "call-put-swap": value(swap=True)}
    inst = {"type": kind, "underlying": "XYZ common stock", "expiry": d["exp"].isoformat(),
            "exercise": "European",
            "legs": [{"option": cp, "strike": k, "position": "long" if n > 0 else "short",
                      "quantity": abs(n)} for cp, k, n in legs],
            "unit": "values per one share of underlying"}
    return Instance(
        iid, AREA, 2, "options.strategy-value", inst, _market(d),
        question=(f"Value the {kind} with the Black-Scholes-Merton model (continuous dividend yield): "
                  "give the net value and the net delta per share."),
        outputs=outputs, answers=answers, check={"value": tot, "delta": dlt},
        variants=_variants(outputs, answers, raw),
        sources=["answers: closed-form BSM per leg", "check: QuantLib BlackCalculator per leg on the forward"],
    )


# ---------------------------------------------------------------- money-market rate (L3)

def mm_to_continuous(r_mm: float, days: int) -> float:
    """Simple ACT/360 rate for `days` -> continuously compounded ACT/365F rate."""
    return math.log(1 + r_mm * days / 360) / (days / 365)


def _build_mm(rng: random.Random, iid: str) -> Instance:
    d = _draw(rng, 30, 365)
    r_mm = round(rng.uniform(0.02, 0.09), 4)
    r_c = mm_to_continuous(r_mm, d["days"])
    a = _args(d, r=r_c)
    today = _qd(d["val"])
    ql.Settings.instance().evaluationDate = today
    curve = ql.FlatForward(today, r_mm, ql.Actual360(), ql.Simple, ql.Annual)
    opt, _ = ql_option(d["S"], d["K"], d["val"], d["exp"], 0.0, d["q"], d["vol"], d["cp"], curve)
    rc_ql = ql.InterestRate(r_mm, ql.Actual360(), ql.Simple, ql.Annual).equivalentRate(
        ql.Actual365Fixed(), ql.Continuous, ql.Annual, today, _qd(d["exp"])).rate()
    outputs = [Output("r_continuous", "%", Tolerance("bp", 0.1),
                      "the risk-free rate as a continuously compounded ACT/365F rate"),
               Output("price", "USD", PRICE_TOL, f"BSM value of the {d['cp']} per share")]
    answers = {"r_continuous": 100 * r_c, "price": bsm_price(**a)}
    r365 = math.log(1 + r_mm * d["days"] / 365) / d["T"]
    raw = {"rate-not-converted": {"r_continuous": 100 * r_mm, "price": bsm_price(**_args(d, r=r_mm))},
           "act365-simple-conversion": {"r_continuous": 100 * r365, "price": bsm_price(**_args(d, r=r365))},
           "no-dividend-adjustment": {"price": bsm_price(**_args(d, r=r_c, q=0.0))},
           "call-put-swap": {"price": bsm_price(**_args(d, r=r_c, cp=_other(d["cp"])))}}
    m = _market(d, with_rate=False)
    m["usd_deposit_rate"] = {"value_pct": round(100 * r_mm, 2), "tenor": f"{d['days']} days "
                             "(matches the option)", "quote": "money-market: simple interest, ACT/360"}
    return Instance(
        iid, AREA, 3, "options.money-market-rate", _instrument(d), m,
        question=(f"Price the European {d['cp']} with the Black-Scholes-Merton model. The only rate "
                  "available is the USD money-market deposit quote for the option's tenor; convert it "
                  "to the continuously compounded ACT/365F rate the model needs and report both."),
        outputs=outputs, answers=answers,
        check={"r_continuous": 100 * rc_ql, "price": opt.NPV()},
        variants=_variants(outputs, answers, raw),
        sources=["answers: ln(1 + r·d/360)/(d/365), then closed-form BSM",
                 ("check: QuantLib FlatForward(Simple, Actual360) curve in AnalyticEuropeanEngine; "
                 "InterestRate.equivalentRate")],
    )


for _name, _lvl, _build, _desc in (
    ("bsm-price", 1, _build_price, "BSM European price with dividend yield"),
    ("put-call-parity", 1, _build_parity, "put-call parity residual"),
    ("bsm-greeks", 2, _build_greeks, "BSM greeks in quoting units"),
    ("implied-vol", 2, _build_iv, "implied vol from a price"),
    ("strategy-value", 2, _build_strategy, "vertical spread or straddle value and delta"),
    ("money-market-rate", 3, _build_mm, "simple ACT/360 rate converted to continuous"),
):
    register(Template(f"{AREA}.{_name}", AREA, _lvl, _build, _desc))
