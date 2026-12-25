"""Build an American option book: both engines value every position, and the book is written
only when they agree within a tenth of the task tolerance.

    python -m valuation_bench.american.book --book PATH --out PATH

Order, fixed: the QuantLib anchor table must pass for both engines (else AnchorFailure); the
book loads; each engine solves implied vol and computes greeks on its own; `compare` raises
core.Disagreement on any position, stock or book field; only then is `--out` written.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from valuation_bench.american import anchors, engine_crr, engine_ql, inputs
from valuation_bench.american.inputs import (
    AGREEMENT_FRACTION,
    DOLLAR_GAMMA_MOVE,
    TOLERANCES,
    TOTAL_TOLERANCES,
    UNITS,
    Book,
    Position,
)
from valuation_bench.core import Disagreement, write_json

ENGINES: tuple[ModuleType, ...] = (engine_ql, engine_crr)  # the first gives the answers


@dataclass(frozen=True)
class PositionResult:
    id: str
    ticker: str
    implied_vol: float
    delta: float  # per option share
    gamma: float  # per option share
    vega: float  # USD per position per vol point
    dv01: float  # USD per position per +0.01% zero shift
    dollar_delta: float  # USD per position
    dollar_gamma: float  # USD per position per 1% spot move

    def values(self) -> dict[str, float]:
        return {k: getattr(self, k) for k in TOLERANCES}


@dataclass(frozen=True)
class BookResult:
    engine: str
    positions: tuple[PositionResult, ...]
    stocks: dict[str, dict[str, float]]  # ticker -> TOTAL_TOLERANCES fields
    book: dict[str, float]


def value_position(book: Book, pos: Position, engine: ModuleType) -> PositionResult:
    spot = book.stocks[pos.ticker].spot
    divs = book.option_dividends(pos)
    iv = engine.implied_vol(pos.option, spot, pos.market_price, book.curve, divs)
    g = engine.greeks(pos.option, spot, iv, book.curve, divs)
    scale = pos.multiplier * pos.contracts
    return PositionResult(pos.id, pos.ticker, iv, g.delta, g.gamma, g.vega * scale, g.dv01 * scale,
                          g.delta * spot * scale, g.gamma * spot ** 2 * DOLLAR_GAMMA_MOVE * scale)


def totals(book: Book, positions: tuple[PositionResult, ...]
           ) -> tuple[dict[str, dict[str, float]], dict[str, float]]:
    """Per-stock and book totals: sums over positions, plus shares x spot in dollar delta."""
    stocks = {}
    for t, s in book.stocks.items():
        mine = [p for p in positions if p.ticker == t]
        row = {k: sum(getattr(p, k) for p in mine) for k in TOTAL_TOLERANCES}
        row["dollar_delta"] += s.shares * s.spot
        stocks[t] = row
    total = {k: sum(row[k] for row in stocks.values()) for k in TOTAL_TOLERANCES}
    return stocks, total


def value_book(book: Book, engine: ModuleType) -> BookResult:
    positions = tuple(value_position(book, p, engine) for p in book.positions)
    stocks, total = totals(book, positions)
    return BookResult(engine.NAME, positions, stocks, total)


def _check(where: str, field: str, a: float, b: float, tol, names: tuple[str, str]) -> None:
    allowed = tol.allowance(a) / AGREEMENT_FRACTION
    if not abs(a - b) <= allowed:
        raise Disagreement(f"{where} {field}: {names[0]}={a!r} vs {names[1]}={b!r} "
                           f"(difference {abs(a - b):.6g} > allowed {allowed:.6g})")


def compare(a: BookResult, b: BookResult) -> None:
    """Raise Disagreement unless every field agrees within its tolerance / AGREEMENT_FRACTION,
    the allowance taken on `a` as core.agree does."""
    names = (a.engine, b.engine)
    if [p.id for p in a.positions] != [p.id for p in b.positions] or set(a.stocks) != set(b.stocks):
        raise Disagreement("the two results cover different positions or stocks")
    for pa, pb in zip(a.positions, b.positions):
        va, vb = pa.values(), pb.values()
        for k, tol in TOLERANCES.items():
            _check(f"position {pa.id}", k, va[k], vb[k], tol, names)
    for t in a.stocks:
        for k, tol in TOTAL_TOLERANCES.items():
            _check(f"stock {t}", k, a.stocks[t][k], b.stocks[t][k], tol, names)
    for k, tol in TOTAL_TOLERANCES.items():
        _check("book", k, a.book[k], b.book[k], tol, names)


def _document(book: Book, results: list[BookResult], engines: tuple[ModuleType, ...]) -> dict:
    by_pos = [{r.engine: r.positions[i] for r in results} for i in range(len(book.positions))]
    positions = []
    for pos, res in zip(book.positions, by_pos):
        row = {"id": pos.id, "ticker": pos.ticker, "right": pos.option.right,
               "strike": pos.option.strike, "expiry": pos.option.expiry.isoformat(),
               "contracts": pos.contracts, "multiplier": pos.multiplier,
               "market_price": pos.market_price,
               "dividends": [{"ex_date": d.ex_date.isoformat(), "amount": d.amount}
                             for d in book.option_dividends(pos)]}
        for name, r in res.items():
            row[name] = r.values()
        positions.append(row)
    stocks = [{"ticker": t, "spot": s.spot, "shares": s.shares,
               **{r.engine: r.stocks[t] for r in results}} for t, s in book.stocks.items()]
    return {
        "book_id": book.book_id,
        "fund": book.fund,
        "valuation_date": book.valuation_date.isoformat(),
        "day_count": inputs.DAY_COUNT,
        "dividend_rule": inputs.DIVIDEND_RULE,
        "dv01_definition": inputs.DV01_DEFINITION,
        "units": dict(UNITS),
        "tolerances": {k: t.to_json() for k, t in TOLERANCES.items()},
        "total_tolerances": {k: t.to_json() for k, t in TOTAL_TOLERANCES.items()},
        "agreement": f"engines agree within tolerance / {AGREEMENT_FRACTION}",
        "anchors": anchors.SOURCE,
        "engines": [{"name": e.NAME, "description": e.describe()} for e in engines],
        "curve": {"dates": [d.isoformat() for d in book.curve.dates],
                  "zero_rates": list(book.curve.rates)},
        "positions": positions,
        "stocks": stocks,
        "book": {r.engine: r.book for r in results},
    }


def build_book(path: Path, out: Path, engines: tuple[ModuleType, ...] | None = None) -> dict:
    """Anchors, then both engines, then `compare`; `out` is written last, only on agreement."""
    engines = ENGINES if engines is None else tuple(engines)
    if len(engines) != 2:
        raise ValueError("build_book needs exactly two engines")
    failures = anchors.check_anchors(engines)
    if failures:
        raise anchors.AnchorFailure(f"{len(failures)} anchor case(s) failed; first: {failures[0]}")
    book = inputs.load_book(path)
    results = [value_book(book, e) for e in engines]
    compare(results[0], results[1])
    doc = _document(book, results, engines)
    write_json(Path(out), doc)
    return doc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m valuation_bench.american.book",
                                 description="Value an American option book with two engines.")
    ap.add_argument("--book", type=Path, required=True, help="a frozen market-data extract")
    ap.add_argument("--out", type=Path, required=True, help="where to write the built book")
    args = ap.parse_args(argv)
    try:
        doc = build_book(args.book, args.out)
    except (Disagreement, anchors.AnchorFailure, ValueError, OSError) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"{doc['book_id']}: {len(doc['positions'])} positions agree; wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
