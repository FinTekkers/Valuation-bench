"""Tier 2 option portfolio ("prices move"): a tier 1 book, one labelled move, the change in value
split into stock, vol, time and rates parts, and a delta hedge resized.

A move is a real quarter roll (`quarter_roll`: the book's next quarter-end extract, its SEC
closes and Treasury par yields, implied vol solved again from the real option prices on that
date) or a `scenario` (every stock price moved by a percent, every par yield shifted by bp, on
the start date). The attribution is a ladder of five full revaluations in ORDER: start, then
stock, vol, time and rates moved one at a time. Each part is a rung minus the one before,
rounded to the cent (half up); the total is the sum of the rounded parts, so it adds up exactly.

This module only changes inputs. Every implied vol, price and greek comes from VB-18's two
engines through the tier 1 template (`options_portfolio.solve` and `values`): answers from
`engine_ql`, the check from `engine_crr`, compared by `core.agree`.

Rulings (25 Dec): a dividend that goes ex between the dates leaves the schedule in the stock
step (the later close is already ex-dividend), so the time step holds no dividend jump, and the
change in value leaves out dividends paid on shares. Hedge units are unrounded, graded to an
absolute half lot. Positions, and the fund's own shares, are the start extract's before and
after the move; only the hedge is resized.

Not in core.REGISTRY, like tier 1: tasks are built from TASKS_FILE, never from an RNG.
"""
from __future__ import annotations

import calendar
import dataclasses
import json
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from functools import cache
from pathlib import Path

from valuation_bench.american import engine_crr, inputs
from valuation_bench.american.inputs import TOLERANCES, TOTAL_TOLERANCES, Book, ParYield, Stock
from valuation_bench.core import DataFile, Instance, Output, Tolerance, agree
from valuation_bench.templates import options_portfolio as tier1

NAME = "options.portfolio-tier2"
AREA, LEVEL = tier1.AREA, tier1.LEVEL
TIER = 2  # prices move
TASKS_FILE = Path(__file__).resolve().parents[1] / "data" / "options_tier2" / "moves.json"
START_FILE, END_FILE = tier1.BOOK_FILE, "book_end.json"
ORDER = ("stock", "vol", "time", "rates")
PARTS = tuple(f"pnl_{k}" for k in ORDER) + ("pnl_total",)
CENT = Decimal("0.01")
# Owner, 25 Dec: each part is graded to an absolute $100. The parts still add up to the cent;
# the limit is about the solver's pricing error, not rounding. Each part is a difference of two
# full revaluations of a ~$6m book, and a correct plain tree (the mean of 500 and 501 steps)
# lands up to about $60 from the answer on a part, so a cent or $25 would fail correct work.
# Leaving an ex-dividend in the schedule until the time step is wrong by thousands, so it fails.
PNL_TOLERANCE = Tolerance("absolute", 100.0)
HEDGE_TOLERANCE = Tolerance("absolute", 0.5)  # owner, 25 Dec: half a lot, never relative
REPRICE_TOL = 1e-5  # USD per option share: the end vol must reprice the real end price


class MoveError(ValueError):
    """A move this template cannot set as a task."""


@dataclass(frozen=True)
class Move:
    kind: str  # "quarter_roll" | "scenario"
    to_extract: str | None = None  # quarter_roll: the end extract's file stem in MARKET_DIR
    stock_pct: Decimal | None = None  # scenario: every stock price x (1 + pct / 100)
    par_bp: Decimal | None = None  # scenario: every par yield + bp / 100 (percent points)

    def __post_init__(self):
        if self.kind == "quarter_roll":
            if not self.to_extract or self.stock_pct is not None or self.par_bp is not None:
                raise MoveError("a quarter_roll names its end extract and no scenario size")
        elif self.kind == "scenario":
            if self.to_extract or (self.stock_pct is None and self.par_bp is None):
                raise MoveError("a scenario has a stock_pct or a par_bp and no end extract")
        else:
            raise MoveError(f"unknown move kind {self.kind!r}")

    @property
    def scenario(self) -> bool:
        """True unless the move is a real quarter-end price (the one place this is set)."""
        return self.kind != "quarter_roll"

    @property
    def size(self) -> str:
        """The scenario's size, e.g. "+10%" or "+10%, +25bp"; empty for a real roll."""
        parts = [f"{self.stock_pct:+}%" if self.stock_pct is not None else "",
                 f"{self.par_bp:+}bp" if self.par_bp is not None else ""]
        return ", ".join(p for p in parts if p)

    @property
    def label(self) -> str:
        if not self.scenario:
            return "real quarter-end move"
        parts = [f"stock {self.stock_pct:+}%" if self.stock_pct is not None else "",
                 f"par yields {self.par_bp:+}bp" if self.par_bp is not None else ""]
        return ", ".join(p for p in parts if p)

    @classmethod
    def from_json(cls, d: dict) -> Move:
        num = lambda k: Decimal(str(d[k])) if d.get(k) is not None else None
        return cls(d.get("kind", ""), d.get("to_extract"), num("stock_pct"), num("par_bp"))


@dataclass(frozen=True)
class Hedge:
    ticker: str
    lot_shares: int  # shares a unit: 1 = shares, 100 = round lots


@dataclass(frozen=True)
class Spec:
    id: str
    book: str  # a tier 1 practice book: its file stem in MARKET_DIR
    move: Move
    hedge: Hedge

    @classmethod
    def from_json(cls, d: dict) -> Spec:
        h = d["hedge"]
        return cls(d["id"], d["book"], Move.from_json(d["move"]),
                   Hedge(h["ticker"], int(h["lot_shares"])))


Vols = tuple[float, ...]  # one implied vol per position, in book order


@dataclass(frozen=True)
class Rung:
    book: Book
    vols: Vols


@dataclass(frozen=True)
class Evaluation:
    """One engine's view of one task: the five rungs, their values and every output."""

    engine: str
    rungs: tuple[Rung, ...]
    values: tuple[float, ...]  # book value at each rung, USD
    parts: dict[str, Decimal]  # PARTS, rounded to the cent
    answers: dict[str, float]


# --- the move layer: inputs only -------------------------------------------------------------

def _option_key(row: dict) -> tuple:
    return row["ticker"], row["right"], Decimal(str(row["strike"])), row["expiry"]


def next_quarter_end(d: date) -> date:
    """The last day of the quarter after the one `d` falls in."""
    first = date(d.year, (d.month - 1) // 3 * 3 + 1, 1)  # first day of d's quarter
    nxt = inputs.add_months(first, 3)
    return date(nxt.year, nxt.month + 2, calendar.monthrange(nxt.year, nxt.month + 2)[1])


def roll_eligible(start: dict, end: dict) -> bool:
    """A real roll needs the same fund's extract for the next quarter end that lists every
    option of the start extract (ticker, right, strike, expiry) with a value_usd."""
    try:
        if start["fund"]["name"] != end["fund"]["name"]:
            return False
        if date.fromisoformat(end["as_of"]) != next_quarter_end(date.fromisoformat(start["as_of"])):
            return False
        priced = {_option_key(r) for r in end["rows"]
                  if r.get("kind") == "option" and r.get("value_usd") not in (None, "")}
        wanted = [_option_key(r) for r in start["rows"] if r.get("kind") == "option"]
    except (KeyError, TypeError, ValueError):
        return False
    return bool(wanted) and all(k in priced for k in wanted)


def went_ex(book: Book, end: date) -> dict[str, tuple[inputs.Dividend, ...]]:
    """Each stock's dividends with start date < ex-date <= end (paid between the dates)."""
    out = {t: tuple(d for d in ds if book.valuation_date < d.ex_date <= end)
           for t, ds in book.dividends.items()}
    return {t: ds for t, ds in out.items() if ds}


def _drop_ex(book: Book, end: date) -> dict[str, tuple[inputs.Dividend, ...]]:
    gone = went_ex(book, end)
    return {t: tuple(d for d in ds if d not in gone.get(t, ())) for t, ds in book.dividends.items()}


def _with_par(book: Book, val: date, par: list[tuple[str, float]]) -> Book:
    """`book` on valuation date `val` with par yields (tenor, %) and the curve bootstrapped
    from them; pillars are `val` plus each tenor."""
    yields = tuple(ParYield(t, inputs.pillar_date(val, t), y) for t, y in par)
    return dataclasses.replace(book, valuation_date=val, par_yields=yields,
                               curve=inputs.bootstrap_par(val, list(yields)))


def _par(book: Book) -> list[tuple[str, float]]:
    return [(p.tenor, p.yield_pct) for p in book.par_yields]


def end_books(start: Book, move: Move, end: Book | None = None) -> tuple[Book, Book, Book, Book]:
    """The book after the stock, vol, time and rates steps (vols aside). Inputs only: spot,
    date, par curve, dividends and, at the end, the real end option prices. `end` is the end
    extract for a roll."""
    if move.scenario:
        stocks = start.stocks
        if move.stock_pct is not None:
            k = 1 + float(move.stock_pct) / 100
            stocks = {t: dataclasses.replace(s, spot=s.spot * k) for t, s in start.stocks.items()}
        b1 = dataclasses.replace(start, stocks=stocks)
        b4 = b1 if move.par_bp is None else _with_par(
            b1, start.valuation_date, [(t, y + float(move.par_bp) / 100) for t, y in _par(start)])
        return b1, b1, b1, b4
    if end is None:
        raise MoveError("a quarter roll needs its end extract")
    missing = set(start.stocks) - set(end.stocks)
    if missing:
        raise MoveError(f"{end.book_id}: no end close for {sorted(missing)}")
    stocks = {t: Stock(t, end.stocks[t].spot, s.shares) for t, s in start.stocks.items()}
    b1 = dataclasses.replace(start, stocks=stocks, dividends=_drop_ex(start, end.valuation_date))
    b3 = _with_par(b1, end.valuation_date, _par(start))  # par curve held by tenor
    prices = {(p.ticker, p.option): p.market_price for p in end.positions}
    positions = tuple(dataclasses.replace(p, market_price=prices[(p.ticker, p.option)])
                      for p in start.positions)
    b4 = dataclasses.replace(b3, par_yields=end.par_yields, curve=end.curve, positions=positions)
    return b1, b1, b3, b4


# --- the ladder: every price from the tier 1 truths ------------------------------------------

def book_value(book: Book, vols: Vols, engine, known: list[float] | None = None) -> float:
    """Option positions at `vols`, every one repriced in full, plus the fund's own shares."""
    prices = known if known is not None else [
        engine.price(p.option, book.stocks[p.ticker].spot, v, book.curve, book.option_dividends(p))
        for p, v in zip(book.positions, vols, strict=True)]
    return (sum(px * p.multiplier * p.contracts for p, px in zip(book.positions, prices, strict=True))
            + sum(s.shares * s.spot for s in book.stocks.values()))


def round_cent(x: float) -> Decimal:
    return Decimal(x).quantize(CENT, rounding=ROUND_HALF_UP)


def attribution(values: tuple[float, ...]) -> dict[str, Decimal]:
    """Each part is its rung minus the one before, rounded to the cent; the total is the sum
    of the rounded parts."""
    if len(values) != len(ORDER) + 1:
        raise ValueError(f"a ladder has {len(ORDER) + 1} rungs, got {len(values)}")
    parts = {f"pnl_{k}": round_cent(b - a) for k, a, b in zip(ORDER, values, values[1:])}
    parts["pnl_total"] = sum(parts.values(), Decimal(0))
    return parts


def hedge_units(book: Book, deltas: dict[str, float], hedge: Hedge) -> float:
    """Lots of the hedge stock that zero its options' delta: -(sum of position deltas in
    shares) / lot_shares, unrounded. `deltas` are tier 1 `<key>.delta` outputs."""
    mine = [p for p in book.positions if p.ticker == hedge.ticker]
    if not mine:
        raise MoveError(f"{book.book_id}: no option on the hedge stock {hedge.ticker}")
    if hedge.lot_shares <= 0:
        raise MoveError("lot_shares must be positive")
    return -sum(deltas[f"{tier1.position_key(p)}.delta"] for p in mine) / hedge.lot_shares


def _load(stem: str) -> Book:
    return inputs.load_book(tier1.MARKET_DIR / f"{stem}.json")


@cache
def _start(stem: str, engine) -> tuple[Book, tier1.Solved]:
    book = _load(stem)
    tier1.check_mix(book)
    return book, tier1.solve(book, engine)


@cache
def evaluate(spec: Spec, engine) -> Evaluation:
    """Every output of one task with one engine (an `american` engine module, or anything with
    its `implied_vol`, `greeks` and `price`). Raises MoveError for a roll on a book that fails
    `roll_eligible`, or when the end vols do not reprice the real end prices."""
    start, solved0 = _start(spec.book, engine)
    end = None
    if not spec.move.scenario:
        a, b = (json.loads((tier1.MARKET_DIR / f"{s}.json").read_text())
                for s in (spec.book, spec.move.to_extract))
        if not roll_eligible(a, b):
            raise MoveError(f"{spec.id}: {spec.move.to_extract} is not the next quarter end "
                            f"of {spec.book} pricing every option; use a scenario move")
        end = _load(spec.move.to_extract)
    b1, b2, b3, b4 = end_books(start, spec.move, end)
    vols0 = tuple(iv for iv, _ in solved0)
    if spec.move.scenario:  # vols held: the end greeks at the start vols
        solved4 = [(v, engine.greeks(p.option, b4.stocks[p.ticker].spot, v, b4.curve,
                                     b4.option_dividends(p)))
                   for p, v in zip(b4.positions, vols0)]
    else:  # implied vol solved again from the real end prices
        solved4 = tier1.solve(b4, engine)
        for p, (_, g) in zip(b4.positions, solved4):
            if abs(g.price - p.market_price) > REPRICE_TOL:
                raise MoveError(f"{spec.id} {p.id}: end vol reprices {g.price}, not the real "
                                f"{p.market_price}")
    vols4 = tuple(iv for iv, _ in solved4)
    rungs = (Rung(start, vols0), Rung(b1, vols0), Rung(b2, vols4), Rung(b3, vols4), Rung(b4, vols4))
    values: list[float] = []
    for i, r in enumerate(rungs):
        if i and r == rungs[i - 1]:  # an unchanged rung: the same revaluation
            values.append(values[-1])
        elif i in (0, len(rungs) - 1):
            values.append(book_value(r.book, r.vols, engine,
                                     [g.price for _, g in (solved0 if i == 0 else solved4)]))
        else:
            values.append(book_value(r.book, r.vols, engine))
    parts = attribution(tuple(values))
    before, after = tier1.values(start, solved0), tier1.values(b4, solved4)
    out: dict[str, float] = {}
    for p in start.positions:
        k = tier1.position_key(p)
        for g in ("delta", "dv01"):
            out[f"{k}.{g}_before"], out[f"{k}.{g}_after"] = before[f"{k}.{g}"], after[f"{k}.{g}"]
    for g in ("delta_usd", "dv01_usd"):
        out[f"total.{g}_before"], out[f"total.{g}_after"] = before[f"total.{g}"], after[f"total.{g}"]
    out.update({k: float(v) for k, v in parts.items()})
    out["hedge_units_before"] = hedge_units(start, before, spec.hedge)
    out["hedge_units_after"] = hedge_units(b4, after, spec.hedge)
    return Evaluation(engine.NAME, rungs, tuple(values), parts, out)


# --- the task -------------------------------------------------------------------------------

def outputs(book: Book) -> list[Output]:
    outs = []
    for when, at in (("before", "at the start state"), ("after", "at the end state")):
        for pos in book.positions:
            k, q = tier1.position_key(pos), abs(pos.multiplier * pos.contracts)
            outs += [
                Output(f"{k}.delta_{when}", "shares", tier1._scaled(TOLERANCES["delta"], q),
                       f"position delta {at}: per-share delta x shares per contract x contracts"),
                Output(f"{k}.dv01_{when}", "USD per bp", TOLERANCES["dv01"],
                       f"position value change for +1 bp on every zero rate, {at}, vol held"),
            ]
        outs += [
            Output(f"total.delta_usd_{when}", "USD", TOTAL_TOLERANCES["dollar_delta"],
                   f"book dollar delta {at}: position delta x spot, plus the fund's shares x spot"),
            Output(f"total.dv01_usd_{when}", "USD per bp", TOTAL_TOLERANCES["dv01"],
                   f"sum of position DV01 {at}"),
        ]
    for k in ORDER:
        outs.append(Output(f"pnl_{k}", "USD", PNL_TOLERANCE,
                           f"the {k} part of the change in book value, rounded to the cent"))
    outs.append(Output("pnl_total", "USD", PNL_TOLERANCE, "the sum of the four rounded parts"))
    for when in ("before", "after"):
        outs.append(Output(f"hedge_units_{when}", "lots", HEDGE_TOLERANCE,
                           f"hedge lots {when} the move that zero the hedge stock's option delta, "
                           "unrounded"))
    return outs


def question(spec: Spec, start: Book, end_date: date) -> str:
    m, h = spec.move, spec.hedge
    s0, s1 = start.valuation_date.isoformat(), end_date.isoformat()
    lot = "1 share" if h.lot_shares == 1 else f"{h.lot_shares} shares"
    if m.scenario:
        how = []
        if m.stock_pct is not None:
            how.append(f"every stock price is multiplied by 1 + ({m.stock_pct:+}) / 100")
        if m.par_bp is not None:
            how.append(f"every par yield in `{START_FILE}` moves by {m.par_bp:+} bp (0.01 "
                       "percentage points each), tenor by tenor, and the zero curve is "
                       "bootstrapped again from the moved par yields")
        move = (f"The move is a labelled scenario, not a real price: {m.label} (size {m.size}), "
                f"applied at once on {s0}: {'; '.join(how)}. The date does not move, so the end "
                f"date is {s0}, and each option keeps its start vol after the move. ")
        stock_to, vol_to = "its scenario price", "its own start vol (unchanged)"
        rates_to = ("the scenario par yields" if m.par_bp is not None
                    else "the start par yields (unchanged)")
    else:
        move = (f"`{END_FILE}` is the same fund's frozen market data for {s1}, the next quarter "
                f"end and the end date: the real closes from its SEC filing and the US Treasury "
                f"par yields for that day. The move is the {m.label} from {s0} to {s1}. Solve "
                "each option's end vol from its real end market price in "
                f"`{END_FILE}`, on the end date, end stock price, end par yields and the start "
                "dividend schedule after the stock step's change. ")
        stock_to, vol_to, rates_to = ("its real end close", "its own end vol",
                                      f"the end par yields in `{END_FILE}`")
    return (
        f"You run risk for {start.fund}. `{START_FILE}` is the fund's frozen market data for "
        f"{s0}, the start date: its option positions, stock prices, US Treasury par yields and "
        "projected dividends. " + move +
        "Option positions and the fund's own shares are the start file's before and after the "
        "move (a later filing's contracts are not used); only the hedge is resized. "
        "Each option's start vol is its implied vol at its start market price. "
        + tier1.CONVENTIONS +
        "The book's value is the sum of its option positions' values (American price per share "
        "x shares_per_contract x contracts) plus the fund's own shares of each stock x its "
        "price; it leaves out dividends paid on shares. "
        "Split the change in the book's value into four parts by full revaluation, in this "
        "order: stock, vol, time, rates. Start from the start state; each step changes one set "
        "of inputs and revalues the whole book, every option repriced in full (no greeks or "
        "Taylor expansion), and the part is the new value minus the value before the step. "
        f"(1) stock: every stock price moves to {stock_to}; each option keeps its own start "
        "vol; the date and par curve stay at the start. A dividend whose ex-date is after the "
        "start date and on or before the end date leaves the schedule in this step, because "
        "the end close is already ex-dividend. "
        f"(2) vol: each option's vol moves to {vol_to}; stock prices stay at the end, the date "
        "and par curve at the start. "
        "(3) time: the valuation date moves to the end date. The par curve is held by tenor: "
        "the start par yields at the same tenors, pillars counted from the end date, "
        "bootstrapped again, so each option rolls down the curve. The dividend schedule is the "
        "one after the stock step, so this step holds no dividend jump. "
        f"(4) rates: the par yields move to {rates_to}, tenor by tenor; the book is then at its "
        "end state. "
        "Round each part to the cent (half up), and report pnl_total as the sum of the four "
        "rounded parts; it can differ by a cent or two from rounding the end value minus the "
        "start value. "
        "For each option position report delta in shares (per-share delta x "
        "shares_per_contract x contracts, so a written option has the opposite sign to a "
        "bought one) and DV01 in USD per bp (the change in position value when every "
        "continuously compounded zero rate rises 1 bp (0.01%), vol held, positive when the "
        "position gains as rates rise), before the move (the start state, start vol) and after "
        "it (the end state, end vol). Report the book's delta_usd (the sum of position delta x "
        "spot plus the fund's own shares of each stock x spot) and dv01_usd (the sum of "
        "position DV01) in USD, before and after. "
        f"Hedge: the fund hedges the delta of its {h.ticker} options with {h.ticker} shares, "
        f"in lots of {lot}. Report hedge_units_before and hedge_units_after: the lots to hold "
        f"so that the {h.ticker} option positions' delta plus the hedge is zero, that is minus "
        f"the sum of their deltas in shares / {h.lot_shares}, before and after the move; "
        "unrounded (a fraction of a lot is fine), positive to hold shares. The fund's own "
        f"{h.ticker} shares are not part of the hedge. "
        + tier1.NO_LIBRARY
    )


def build_task(spec: Spec) -> Instance:
    """One tier 2 task. Raises MoveError (see `evaluate`), tier1.BookError for a book that fails
    `check_mix`, and core.Disagreement unless the two engines agree on every output within a
    tenth of its tolerance."""
    from valuation_bench.american import engine_ql

    ans, chk = evaluate(spec, engine_ql), evaluate(spec, engine_crr)
    start, b4 = ans.rungs[0].book, ans.rungs[-1].book
    outs = outputs(start)
    files = [DataFile(START_FILE, (tier1.MARKET_DIR / f"{spec.book}.json").read_bytes(),
                      "the fund's frozen market data on the start date")]
    market = {"start_date": start.valuation_date.isoformat(),
              "end_date": b4.valuation_date.isoformat(), "data_file": START_FILE}
    if not spec.move.scenario:
        files.append(DataFile(END_FILE, (tier1.MARKET_DIR / f"{spec.move.to_extract}.json")
                              .read_bytes(), "the same fund's frozen market data on the end date"))
        market["end_data_file"] = END_FILE
    market.update({
        "scenario": spec.move.scenario,
        "move": {"kind": spec.move.kind, "label": spec.move.label, "size": spec.move.size},
        "order": list(ORDER), "method": "full revaluation, one input set per step",
        "hedge": {"ticker": spec.hedge.ticker, "lot_shares": spec.hedge.lot_shares},
    })
    positions = [{"output_prefix": tier1.position_key(p), "ticker": p.ticker,
                  "right": p.option.right, "strike": p.option.strike,
                  "expiry": p.option.expiry.isoformat(), "contracts": p.contracts,
                  "shares_per_contract": p.multiplier} for p in start.positions]
    inst = Instance(
        f"options-portfolio-tier2-practice-{spec.id}", AREA, LEVEL, NAME,
        instrument={"type": "American equity option book", "fund": start.fund,
                    "book_file": START_FILE, "positions": positions},
        market=market, question=question(spec, start, b4.valuation_date), outputs=outs,
        answers=ans.answers, check=chk.answers,
        sources=[f"answers: {engine_ql.describe()}", f"check: {engine_crr.describe()}",
                 ("every rung priced in full by the tier 1 template's engines "
                  "(options_portfolio.solve and values); the move layer changes inputs only")],
        tracks=["analyst"], files=files, limits=dict(tier1.LIMITS), tier=TIER)
    agree(inst)
    return inst


def specs(path: Path = TASKS_FILE) -> list[Spec]:
    return [Spec.from_json(d) for d in json.loads(Path(path).read_text())["tasks"]]


def practice_instances() -> list[Instance]:
    """One task per entry in TASKS_FILE. Practice answers are public."""
    tier1._require_anchors()
    return [build_task(s) for s in specs()]
