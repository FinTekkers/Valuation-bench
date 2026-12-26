"""Tier 1 option portfolio ("risk of one book"): one task per frozen American option book.

A book is a VB-17 market-data extract (`data/market/*.json`): option, stock, Treasury par-yield
and dividend rows for one fund on one date. The task asks for each option position's implied
vol, delta, gamma, vega and DV01, and the book's dollar delta, dollar gamma, vega and DV01.

Both calculations are VB-18's (`valuation_bench.american`): answers from the QuantLib finite
difference engine (`engine_ql`), the check from the numpy CRR tree (`engine_crr`), on the zero
curve `inputs.bootstrap_par` builds from the par yields. Units, bumps and tolerances are
`american.inputs`'; a position's delta, gamma, vega and DV01 are signed by its contracts x
shares per contract. Variants are the answer engine re-run on a changed input.

Not in core.REGISTRY: a task is built from a book file, never drawn from an RNG, so it never
joins a generated dev or v0.2 set. The practice set is PRACTICE_BOOKS (`practice_instances`);
a scored set is built from a directory of books kept outside the repo (`scored_instances`).

Importing this module needs numpy only; QuantLib is imported when answers are computed.
`reference` is the numpy-only calculation from the shipped book file alone.
"""
from __future__ import annotations

import dataclasses
import json
import math
import re
from pathlib import Path

from valuation_bench.american import engine_crr, inputs
from valuation_bench.american.inputs import (
    DOLLAR_GAMMA_MOVE,
    DV01_SHIFT,
    IV_BRACKET,
    IV_XTOL,
    TOLERANCES,
    TOTAL_TOLERANCES,
    VEGA_H,
    VOL_POINT,
    Book,
    Dividend,
    Greeks,
    OptionSpec,
    Position,
    ZeroCurve,
    brent,
    year_frac,
)
from valuation_bench.core import DataFile, Instance, Output, Tolerance, agree

NAME = "options.portfolio"
AREA = "options"
LEVEL = 3
TIER = 1  # risk of one book
LIMITS = {"max_calls": 20, "timeout_s": 1200, "sandbox_s": 120}  # owner, tier 1
BOOK_FILE = "book.json"
MARKET_DIR = Path(__file__).resolve().parents[1] / "data" / "market"
# The VB-17 books that pass `check_mix`. zega-2026-10-31 is left out: three long puts on one
# stock (SPY), so its totals could be guessed from one position.
PRACTICE_BOOKS = ("camelot-2025-09-30", "camelot-2025-12-31")
VARIANT_NAMES = ("contracts_as_shares", "short_sign_lost", "european_for_american", "par_as_zero")

Solved = list[tuple[float, Greeks] | None]  # per position: (implied vol, per-share greeks)


class BookError(ValueError):
    """A book this template cannot set as a task."""


def check_mix(book: Book) -> None:
    """Raise BookError unless the book has a long and a short option, or options on two stocks,
    so no total can be guessed from a single position."""
    if not book.positions:
        raise BookError(f"{book.book_id}: no option positions")
    longs = any(p.contracts > 0 for p in book.positions)
    shorts = any(p.contracts < 0 for p in book.positions)
    tickers = {p.ticker for p in book.positions}
    if not (longs and shorts) and len(tickers) < 2:
        side = "long" if longs else "short"
        raise BookError(f"{book.book_id}: every option is {side} and all are on {min(tickers)}; "
                        "a book needs a long and a short option, or options on two stocks")


def position_key(pos: Position) -> str:
    """The output prefix for a position, e.g. akam_call_75_20270115."""
    o = pos.option
    strike = f"{o.strike:g}".replace(".", "p")
    return re.sub(r"[^a-z0-9_]", "", f"{pos.ticker}_{o.right}_{strike}_{o.expiry:%Y%m%d}".lower())


def _scaled(tol: Tolerance, k: float) -> Tolerance:
    """`tol` for a value k times the size of the one it was set for."""
    value = tol.value * k if tol.kind == "absolute" else tol.value
    return Tolerance(tol.kind, value, tol.floor * k)


# Vega as the answer engine measures it (`engine_crr.greeks`), stated in the question and the
# vega output's description from the same constants.
VEGA_DEFINITION = (f"slope of position value against vol at the implied vol, x {VOL_POINT:g}, "
                   f"measured as V(vol + {VEGA_H:g}) - V(vol - {VEGA_H:g})")


def outputs(book: Book) -> list[Output]:
    outs = []
    for pos in book.positions:
        k, q = position_key(pos), abs(pos.multiplier * pos.contracts)
        outs += [
            Output(f"{k}.implied_vol", "%", _scaled(TOLERANCES["implied_vol"], 100),
                   "implied volatility that reprices the option to its market price"),
            Output(f"{k}.delta", "shares", _scaled(TOLERANCES["delta"], q),
                   "position delta: per-share delta x shares per contract x contracts"),
            Output(f"{k}.gamma", "shares per $1", _scaled(TOLERANCES["gamma"], q),
                   "position gamma: per-share gamma x shares per contract x contracts"),
            Output(f"{k}.vega", "USD per vol point", TOLERANCES["vega"],
                   VEGA_DEFINITION),
            Output(f"{k}.dv01", "USD per bp", TOLERANCES["dv01"],
                   "position value change for +1 bp on every zero rate, implied vol held"),
        ]
    t = TOTAL_TOLERANCES
    outs += [
        Output("total.delta_usd", "USD", t["dollar_delta"],
               "book dollar delta: sum of position delta x spot, plus the fund's own shares x spot"),
        Output("total.gamma_usd", "USD per 1% move", t["dollar_gamma"],
               "book dollar gamma: sum of position gamma x spot^2 x 0.01"),
        Output("total.vega_usd", "USD per vol point", t["vega"], "sum of position vega"),
        Output("total.dv01_usd", "USD per bp", t["dv01"], "sum of position DV01"),
    ]
    return outs


def solve(book: Book, engine, partial: bool = False) -> Solved:
    """Implied vol and per-share greeks for every position with `engine` (an `american` engine
    module, or anything with its `implied_vol` and `greeks`). With `partial`, a position the
    engine cannot solve is None (a variant then leaves it out); otherwise the error is raised."""
    out: Solved = []
    for pos in book.positions:
        spot, divs = book.stocks[pos.ticker].spot, book.option_dividends(pos)
        try:
            iv = engine.implied_vol(pos.option, spot, pos.market_price, book.curve, divs)
            out.append((iv, engine.greeks(pos.option, spot, iv, book.curve, divs)))
        except ValueError:
            if not partial:
                raise
            out.append(None)
    return out


def values(book: Book, solved: Solved) -> dict[str, float]:
    """Every output from solved positions; the totals only when every position solved."""
    out: dict[str, float] = {}
    delta_usd = sum(s.shares * s.spot for s in book.stocks.values())  # the fund's own shares
    gamma_usd = vega_usd = dv01_usd = 0.0
    for pos, sv in zip(book.positions, solved, strict=True):
        if sv is None:
            continue
        iv, g = sv
        k, q, spot = position_key(pos), pos.multiplier * pos.contracts, book.stocks[pos.ticker].spot
        out.update({f"{k}.implied_vol": iv * 100, f"{k}.delta": g.delta * q,
                    f"{k}.gamma": g.gamma * q, f"{k}.vega": g.vega * q, f"{k}.dv01": g.dv01 * q})
        delta_usd += g.delta * spot * q
        gamma_usd += g.gamma * spot ** 2 * DOLLAR_GAMMA_MOVE * q
        vega_usd += g.vega * q
        dv01_usd += g.dv01 * q
    if all(sv is not None for sv in solved):
        out.update({"total.delta_usd": delta_usd, "total.gamma_usd": gamma_usd,
                    "total.vega_usd": vega_usd, "total.dv01_usd": dv01_usd})
    return out


def reference(path: Path) -> dict[str, float]:
    """The numpy-only calculation (VB-18's CRR tree) from one book file: the task's check."""
    book = inputs.load_book(Path(path))
    return values(book, solve(book, engine_crr))


# --- variants: the answer engine on a changed input -------------------------------------------

class European:
    """Black-Scholes European exercise on the same zero curve and escrowed cash dividends (the
    `european_for_american` variant). Same signatures as the `american` engines."""

    NAME = "european_bs"

    @staticmethod
    def _value(opt: OptionSpec, spot: float, vol: float, curve: ZeroCurve,
               divs: list[Dividend]) -> tuple[float, float, float]:
        if vol <= 0:
            raise ValueError(f"vol must be positive, got {vol}")
        t = year_frac(curve.val, opt.expiry)
        s = spot - sum(d.amount * float(curve.df(year_frac(curve.val, d.ex_date))) for d in divs)
        if s <= 0:
            raise ValueError("spot minus the PV of dividends is not positive")
        df = float(curve.df(t))
        sd = vol * math.sqrt(t)
        d1 = (math.log(s / (opt.strike * df)) + sd * sd / 2) / sd
        d2 = d1 - sd
        n = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
        pdf = math.exp(-d1 * d1 / 2) / math.sqrt(2 * math.pi)
        gamma = pdf / (s * sd)
        if opt.right == "call":
            return s * n(d1) - opt.strike * df * n(d2), n(d1), gamma
        return opt.strike * df * n(-d2) - s * n(-d1), n(d1) - 1, gamma

    @classmethod
    def price(cls, opt, spot, vol, curve, divs) -> float:
        return cls._value(opt, spot, vol, curve, divs)[0]

    @classmethod
    def greeks(cls, opt, spot, vol, curve, divs) -> Greeks:
        p, delta, gamma = cls._value(opt, spot, vol, curve, divs)
        vega = (cls.price(opt, spot, vol + VEGA_H, curve, divs)
                - cls.price(opt, spot, vol - VEGA_H, curve, divs)) / (2 * VEGA_H) * VOL_POINT
        dv01 = cls.price(opt, spot, vol, curve.shifted(DV01_SHIFT), divs) - p
        return Greeks(p, delta, gamma, vega, dv01)

    @classmethod
    def implied_vol(cls, opt, spot, market_price, curve, divs) -> float:
        lo, hi = IV_BRACKET
        f = lambda v: cls.price(opt, spot, v, curve, divs) - market_price
        if f(lo) > 0 or f(hi) < 0:
            raise ValueError(f"market price {market_price} is outside European prices for vol {lo}..{hi}")
        return brent(f, lo, hi, xtol=IV_XTOL)


def par_as_zero_curve(book: Book) -> ZeroCurve:
    """Each par yield used as if it were the continuously compounded zero rate at its pillar."""
    par = sorted(book.par_yields, key=lambda p: p.pillar)
    rates = [p.yield_pct / 100 for p in par]
    return ZeroCurve(book.valuation_date, (book.valuation_date, *(p.pillar for p in par)),
                     (rates[0], *rates))


def variants(book: Book, solved: Solved, engine) -> dict[str, dict[str, float]]:
    """Every output under each wrong convention (before `keep_distinct`)."""
    def with_positions(**change) -> Book:
        return dataclasses.replace(book, positions=tuple(
            dataclasses.replace(p, **{k: f(p) for k, f in change.items()}) for p in book.positions))

    par_book = dataclasses.replace(book, curve=par_as_zero_curve(book))
    return {
        # the same solved options, scaled by 1 share a contract or by the size without its sign
        "contracts_as_shares": values(with_positions(multiplier=lambda p: 1.0), solved),
        "short_sign_lost": values(with_positions(contracts=lambda p: abs(p.contracts)), solved),
        "european_for_american": values(book, solve(book, European, partial=True)),
        "par_as_zero": values(par_book, solve(par_book, engine, partial=True)),
    }


# --- the task -------------------------------------------------------------------------------

# The conventions every option book task states (tier 2 reuses them word for word).
CONVENTIONS = (
    "Every option is American: it can be exercised on any day up to and including expiry. "
    "An option's market price per share is its value_usd / (contracts x shares_per_contract); "
    "contracts are signed (negative: written by the fund, a short position), and "
    "shares_per_contract is the multiplier. "
    "Day count: ACT/365F (Actual/365 Fixed) for expiries, ex-dates and curve pillars. "
    "Rates: bootstrap continuously compounded zero rates from the par yields (the rows with "
    "kind \"rate\"). A tenor's pillar is the valuation date plus its months (calendar months, "
    "clamped to month end, no business-day roll; the 1.5 Month point is plus 42 days). A par "
    "yield of 6 months or less is one payment of 1 + y x T; a longer one is a semiannual bond "
    "priced at par, coupons y/2 rolled back from the pillar, a short first period accruing "
    "y/2 x its days / the full period's days. Interpolate zero rates linearly in time, flat "
    "before the first pillar and after the last. Do not use a par yield as a zero rate. "
    "Dividends: the rows with kind \"dividend\" are cash amounts per share on their ex-dates; "
    f"{inputs.DIVIDEND_RULE}. "
)
NO_LIBRARY = ("Neither kit has QuantLib or any other finance library: build the curve and an "
              "American pricer (for example a binomial tree) yourself with numpy.")


def question(book: Book) -> str:
    return (
        f"You run risk for {book.fund}. `{BOOK_FILE}` is the fund's frozen market data for "
        f"{book.valuation_date.isoformat()}, the valuation date: its option positions, stock "
        "prices, US Treasury par yields and projected dividends. Work out the risk of the option "
        "book from that file only. "
        + CONVENTIONS +
        "For each option position, report: implied vol in percent (the vol at which the American "
        "price equals the market price); delta in shares and gamma in shares per $1 of spot, both "
        "per-share values x shares_per_contract x contracts, so a written option has the opposite "
        f"sign to a bought one; vega in USD per vol point for the position: the {VEGA_DEFINITION}; "
        "DV01 in USD per bp for the position: the change in position value when every continuously "
        "compounded zero rate rises 1 bp (0.01%), implied vol held, positive when the position "
        "gains as rates rise. "
        "Report the book's totals in USD: delta_usd, the sum of position delta x spot plus the "
        "fund's own shares of each stock x spot (the stock rows held_by the fund; a stock price "
        "from another fund carries no shares); gamma_usd, the sum of position gamma x spot^2 x 0.01 "
        "(USD of delta per 1% spot move); vega_usd and dv01_usd, the sums of position vega and DV01. "
        + NO_LIBRARY
    )


def instance_for(path: Path, iid: str) -> Instance:
    """One task from one book file. Raises BookError for a book that fails `check_mix`, and
    core.Disagreement unless the two engines agree on every output within a tenth of its
    tolerance."""
    from valuation_bench.american import engine_ql
    from valuation_bench.templates.bonds import keep_distinct

    path = Path(path)
    book = inputs.load_book(path)
    check_mix(book)
    outs = outputs(book)
    solved = solve(book, engine_ql)
    answers = values(book, solved)
    positions = [{"output_prefix": position_key(p), "ticker": p.ticker, "right": p.option.right,
                  "strike": p.option.strike, "expiry": p.option.expiry.isoformat(),
                  "contracts": p.contracts, "shares_per_contract": p.multiplier}
                 for p in book.positions]
    inst = Instance(
        iid, AREA, LEVEL, NAME,
        instrument={"type": "American equity option book", "fund": book.fund,
                    "book_file": BOOK_FILE, "positions": positions},
        market={"valuation_date": book.valuation_date.isoformat(), "data_file": BOOK_FILE,
                "par_yields": 'rows with kind "rate" (tenor, par_yield_pct)',
                "stock_prices": 'rows with kind "stock" (price; shares when held_by the fund)',
                "dividends": 'rows with kind "dividend" (ex_date, amount_per_share)',
                "option_prices": 'rows with kind "option": value_usd / (contracts x shares_per_contract)'},
        question=question(book), outputs=outs, answers=answers,
        check=values(book, solve(book, engine_crr)),
        variants=keep_distinct(outs, answers, variants(book, solved, engine_ql)),
        sources=[f"answers: {engine_ql.describe()}", f"check: {engine_crr.describe()}",
                 "both on the zero curve american.inputs.bootstrap_par builds from the par yields",
                 ("variants: the answer engine with 1 share a contract, |contracts|, European "
                  "exercise (Black-Scholes, escrowed dividends) and par yields as zero rates")],
        tracks=["analyst"],
        files=[DataFile(BOOK_FILE, path.read_bytes(),
                        "the fund's frozen market data: option, stock, Treasury par-yield and "
                        "dividend rows")],
        limits=dict(LIMITS), tier=TIER)
    agree(inst)
    return inst


def _require_anchors() -> None:
    """VB-18's gate: both engines match QuantLib's American anchor table before any book."""
    from valuation_bench.american import anchors, engine_ql

    failures = anchors.check_anchors((engine_ql, engine_crr))
    if failures:
        raise anchors.AnchorFailure(f"{len(failures)} anchor case(s) failed; first: {failures[0]}")


def practice_instances() -> list[Instance]:
    """One task per practice book (PRACTICE_BOOKS). Practice answers are public."""
    _require_anchors()
    return [instance_for(MARKET_DIR / f"{b}.json", f"options-portfolio-practice-{b}")
            for b in PRACTICE_BOOKS]


def _practice_data() -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(MARKET_DIR.glob("*-*-*.json"))]


def scored_instances(books_dir: Path, seed: int) -> list[Instance]:
    """One task per book in `books_dir` (kept outside the repo), ids that name no fund or date.
    Raises BookError for a shipped book (practice data is public) or one failing `check_mix`."""
    books_dir = Path(books_dir)
    paths = sorted(books_dir.glob("*.json"))
    if not paths:
        raise BookError(f"{books_dir}: no book files (*.json)")
    shipped = _practice_data()
    for p in paths:
        if json.loads(p.read_text()) in shipped:
            raise BookError(f"{p.name}: a shipped practice book, never a scored one")
    _require_anchors()
    return [instance_for(p, f"options-portfolio-{seed}-{i:03d}") for i, p in enumerate(paths)]
