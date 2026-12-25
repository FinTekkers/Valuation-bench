"""Building an American option book: metrics 2, 3 and 4, the anchor gate and the CLI.

Valuing a book with both engines takes tens of seconds, so each book is valued once per
session (`valued`) and the tests that need engine results share it."""
import dataclasses
import json
import socket
from functools import cache
from pathlib import Path
from types import SimpleNamespace

import pytest

from valuation_bench.american import anchors, engine_crr, engine_ql, inputs
from valuation_bench.american import book as B
from valuation_bench.american.inputs import (
    AGREEMENT_FRACTION,
    DV01_SHIFT,
    TOLERANCES,
    TOTAL_TOLERANCES,
    UNITS,
    Greeks,
    load_book,
)
from valuation_bench.core import Disagreement

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/american/synthetic_practice_book.json"


def practice_books() -> list[Path]:
    """The synthetic fixture and every frozen VB-17 practice book (none is scored)."""
    return [FIXTURE, *sorted((ROOT / "src/valuation_bench/data/market").glob("*-*-*.json"))]


@cache
def valued(path: Path) -> tuple[inputs.Book, tuple[B.BookResult, B.BookResult]]:
    book = load_book(path)
    return book, tuple(B.value_book(book, e) for e in B.ENGINES)


def _pos(book, ticker, right, sign):
    return next(i for i, p in enumerate(book.positions) if p.ticker == ticker
                and p.option.right == right and (p.contracts > 0) == (sign > 0))


# --- metric 2: the two engines agree on every practice book ---------------------------------

def test_fixture_covers_the_cases_that_matter():
    book = load_book(FIXTURE)
    pos = book.positions
    assert 0 < len(pos) < 10
    assert {p.option.right for p in pos} == {"call", "put"}
    assert any(p.contracts > 0 for p in pos) and any(p.contracts < 0 for p in pos)
    deep_put = [p for p in pos if p.option.right == "put"
                and p.option.strike >= 1.2 * book.stocks[p.ticker].spot]
    assert deep_put  # deep in the money: early exercise matters
    assert any(p.option.right == "call" and book.option_dividends(p) for p in pos)
    assert any(d.ex_date > p.option.expiry for p in pos for d in book.dividends.get(p.ticker, ()))
    assert any(s.shares and not any(p.ticker == t for p in pos) for t, s in book.stocks.items())
    assert len(practice_books()) >= 4


@pytest.mark.parametrize("path", practice_books(), ids=lambda p: p.stem)
def test_engines_agree_on_practice_book(path):
    book, (ql_res, crr_res) = valued(path)
    assert [r.engine for r in (ql_res, crr_res)] == [engine_ql.NAME, engine_crr.NAME]
    assert len(ql_res.positions) == len(book.positions) > 0
    B.compare(ql_res, crr_res)  # positions, per-stock totals and book totals, tolerance / 10
    for a, b in zip(ql_res.positions, crr_res.positions):
        assert 0.01 < a.implied_vol < 3.0 and a.implied_vol != b.implied_vol  # solved apart


@pytest.mark.parametrize("level", ["position", "stock", "book"])
def test_compare_allows_a_tenth_of_tolerance_and_no_more(level):
    _, (a, _) = valued(FIXTURE)
    tols = TOLERANCES if level == "position" else TOTAL_TOLERANCES
    for k in tols:
        # the boundary is allowance / AGREEMENT_FRACTION, a tenth of the task tolerance
        for frac, ok in ((0.9 / AGREEMENT_FRACTION, True), (1.1 / AGREEMENT_FRACTION, False)):
            b = _shift(a, level, k, frac)
            if ok:
                B.compare(a, b)
            else:
                with pytest.raises(Disagreement, match=k):
                    B.compare(a, b)


def _shift(r: B.BookResult, level: str, field: str, frac: float) -> B.BookResult:
    """r with `field` moved by frac x its tolerance allowance at one level (the first
    position, the first stock or the book) and nothing else changed."""
    if level == "position":
        p = r.positions[0]
        tol = TOLERANCES[field]
        v = getattr(p, field)
        p = dataclasses.replace(p, **{field: v + frac * tol.allowance(v)})
        return dataclasses.replace(r, positions=(p, *r.positions[1:]))
    tol = TOTAL_TOLERANCES[field]
    if level == "stock":
        t = next(iter(r.stocks))
        row = dict(r.stocks[t])
        row[field] += frac * tol.allowance(row[field])
        return dataclasses.replace(r, stocks={**r.stocks, t: row})
    total = dict(r.book)
    total[field] += frac * tol.allowance(total[field])
    return dataclasses.replace(r, book=total)


def test_implied_vol_is_solved_in_each_engine_on_its_own(monkeypatch):
    book, (ql_res, crr_res) = valued(FIXTURE)
    i = _pos(book, "SYN-A", "call", +1)
    pos = book.positions[i]
    spot, divs = book.stocks[pos.ticker].spot, book.option_dividends(pos)

    def boom(*a, **k):
        raise AssertionError("borrowed the other engine's pricer")

    with monkeypatch.context() as m:
        for name in ("price", "greeks", "implied_vol", "_tree", "_richardson"):
            m.setattr(engine_crr, name, boom)
        iv = engine_ql.implied_vol(pos.option, spot, pos.market_price, book.curve, divs)
    assert iv == pytest.approx(ql_res.positions[i].implied_vol, abs=1e-9)
    with monkeypatch.context() as m:
        for name in ("price", "greeks", "implied_vol", "_option", "_value"):
            m.setattr(engine_ql, name, boom)
        iv = engine_crr.implied_vol(pos.option, spot, pos.market_price, book.curve, divs)
        assert engine_crr.price(pos.option, spot, iv, book.curve, divs) == pytest.approx(
            pos.market_price, abs=1e-6)
    assert iv == pytest.approx(crr_res.positions[i].implied_vol, abs=1e-9)


@pytest.mark.parametrize("path", practice_books(), ids=lambda p: p.stem)
def test_totals_are_sums_of_positions_and_shares(path):
    book, results = valued(path)
    for r in results:
        for t, s in book.stocks.items():
            mine = [p for p in r.positions if p.ticker == t]
            for k in TOTAL_TOLERANCES:
                want = sum(getattr(p, k) for p in mine)
                if k == "dollar_delta":
                    want += s.shares * s.spot
                assert r.stocks[t][k] == pytest.approx(want, rel=1e-12, abs=1e-9)
        for k in TOTAL_TOLERANCES:
            assert r.book[k] == pytest.approx(sum(row[k] for row in r.stocks.values()),
                                              rel=1e-12, abs=1e-9)


def test_dollar_delta_hand_case():
    book = load_book(FIXTURE)
    pos = dataclasses.replace(book.positions[0], contracts=-3.0, multiplier=100.0)
    assert book.stocks[pos.ticker].spot == 100
    fake = SimpleNamespace(NAME="fake", implied_vol=lambda *a: 0.3,
                           greeks=lambda *a: Greeks(5.0, 0.5, 0.02, 0.25, 0.04))
    r = B.value_position(book, pos, fake)
    assert r.dollar_delta == pytest.approx(0.5 * 100 * 100 * -3)  # -15,000 USD
    assert r.dollar_gamma == pytest.approx(0.02 * 100 ** 2 * 0.01 * 100 * -3)
    assert r.vega == pytest.approx(0.25 * 100 * -3)
    assert r.dv01 == pytest.approx(0.04 * 100 * -3)
    stocks, total = B.totals(book, (r,))
    a = book.stocks["SYN-A"]
    assert stocks["SYN-A"]["dollar_delta"] == pytest.approx(-15000 + a.shares * a.spot)
    assert stocks["SYN-B"]["dollar_delta"] == 0  # shares held by another fund do not count
    c = book.stocks["SYN-C"]
    assert stocks["SYN-C"]["dollar_delta"] == c.shares * c.spot and stocks["SYN-C"]["vega"] == 0
    assert total["dollar_delta"] == pytest.approx(-15000 + a.shares * a.spot + c.shares * c.spot)


# --- metric 3: a mismatch raises Disagreement and writes nothing ----------------------------

def _mismatched(monkeypatch, level: str, field: str):
    """build_book with the CRR result moved by 0.2 x allowance (twice the tenth allowed)."""
    _, (ql_res, crr_res) = valued(FIXTURE)
    bad = _shift(crr_res, level, field, 0.2)
    monkeypatch.setattr(anchors, "check_anchors", lambda engines: [])  # gate tested below
    monkeypatch.setattr(B, "value_book",
                        lambda bk, e: ql_res if e is engine_ql else bad)


CASES = ([("position", k) for k in TOLERANCES]
         + [(lvl, k) for lvl in ("stock", "book") for k in TOTAL_TOLERANCES])


@pytest.mark.parametrize(("level", "field"), CASES, ids=[f"{a}-{b}" for a, b in CASES])
def test_forced_mismatch_raises_disagreement_and_writes_nothing(monkeypatch, tmp_path, level,
                                                                field):
    _mismatched(monkeypatch, level, field)
    out = tmp_path / "built" / "book.json"
    with pytest.raises(Disagreement, match=f"{level} .*{field}"):
        B.build_book(FIXTURE, out)
    assert not out.exists() and not out.parent.exists()


def test_cli_stops_on_disagreement(monkeypatch, tmp_path, capsys):
    _mismatched(monkeypatch, "position", "delta")
    book = load_book(FIXTURE)
    out = tmp_path / "built" / "book.json"
    rc = B.main(["--book", str(FIXTURE), "--out", str(out)])
    err = capsys.readouterr().err
    assert rc != 0
    assert "Disagreement" in err and "delta" in err and book.positions[0].id in err
    assert not out.exists() and not out.parent.exists()


# --- metric 1 inside the build: the real anchor check gates it ------------------------------

def test_build_refuses_when_an_engine_misses_the_anchor_table(monkeypatch, tmp_path):
    broken = SimpleNamespace(NAME="broken_crr",
                             price=lambda *a, **k: engine_crr.price(*a, **k) + 1.0)
    calls = []
    monkeypatch.setattr(B, "value_book", lambda *a: calls.append(a))
    monkeypatch.setattr(inputs, "load_book", lambda *a: calls.append(a))
    out = tmp_path / "built" / "book.json"
    with pytest.raises(anchors.AnchorFailure, match="broken_crr"):
        B.build_book(FIXTURE, out, engines=(engine_ql, broken))
    assert calls == []
    assert not out.exists() and not out.parent.exists()


# --- metric 4: DV01 is a +0.01% zero-shift reprice, implied vol held ------------------------

@pytest.mark.parametrize("engine_i", [0, 1], ids=["ql", "crr"])
@pytest.mark.parametrize(("ticker", "right", "sign"),
                         [("SYN-A", "call", +1), ("SYN-A", "put", -1), ("SYN-B", "put", +1)],
                         ids=["long-call-divs", "short-put-divs", "long-put"])
def test_dv01_is_zero_shift_reprice_and_follows_sign(engine_i, ticker, right, sign):
    book, results = valued(FIXTURE)
    engine = B.ENGINES[engine_i]
    i = _pos(book, ticker, right, sign)
    pos, r = book.positions[i], results[engine_i].positions[i]
    spot, divs = book.stocks[ticker].spot, book.option_dividends(pos)
    assert divs or ticker == "SYN-B"
    base = engine.price(pos.option, spot, r.implied_vol, book.curve, divs)
    up = engine.price(pos.option, spot, r.implied_vol, book.curve.shifted(1e-4), divs)
    manual = (up - base) * pos.multiplier * pos.contracts
    assert r.dv01 == pytest.approx(manual, rel=1e-9, abs=1e-9)
    # sign: a call gains and a put loses as rates rise; a written position flips it
    per_share = 1 if right == "call" else -1
    assert (r.dv01 > 0) == (per_share * pos.contracts > 0)


def test_ql_dv01_shifts_every_zero_node_including_t0(monkeypatch):
    book = load_book(FIXTURE)
    pos = book.positions[0]
    seen = []

    def spy(opt, spot, vol, curve, divs, q):
        seen.append(curve)
        return (1.0, 0.5, 0.01)

    monkeypatch.setattr(engine_ql, "_value", spy)
    engine_ql.greeks(pos.option, 100.0, 0.3, book.curve, [])
    shifted = [c for c in seen if c.rates != book.curve.rates and c.dates == book.curve.dates]
    assert len(shifted) == 1
    assert all(b - a == pytest.approx(DV01_SHIFT, abs=1e-15)
               for a, b in zip(book.curve.rates, shifted[0].rates))


# --- the CLI and guardrail 1: no network, the full build --------------------------------------

def _one_option_book(tmp_path) -> Path:
    data = json.loads(FIXTURE.read_text())
    first = next(i for i, r in enumerate(data["rows"]) if r["kind"] == "option")
    data["rows"] = [r for i, r in enumerate(data["rows"]) if r["kind"] != "option" or i == first]
    p = tmp_path / "one-option.json"
    p.write_text(json.dumps(data))
    return p


def test_full_build_runs_with_no_network(monkeypatch, tmp_path):
    def no_socket(*a, **k):
        raise OSError("the build must not open a socket")

    monkeypatch.setattr(socket, "socket", no_socket)
    monkeypatch.setattr(socket, "create_connection", no_socket)
    out = tmp_path / "book.json"
    doc = B.build_book(_one_option_book(tmp_path), out)
    assert out.exists() and len(doc["positions"]) == 1


def test_cli_writes_the_book(monkeypatch, tmp_path, capsys):
    book, (ql_res, crr_res) = valued(FIXTURE)  # the real anchors run; valuation is shared
    monkeypatch.setattr(B, "value_book", lambda bk, e: ql_res if e is engine_ql else crr_res)
    out = tmp_path / "built" / "book.json"
    assert B.main(["--book", str(FIXTURE), "--out", str(out)]) == 0
    assert str(out) in capsys.readouterr().out
    doc = json.loads(out.read_text())
    assert doc["units"] == UNITS
    assert doc["day_count"] == "Actual/365 Fixed"
    assert [p["id"] for p in doc["positions"]] == [p.id for p in book.positions]
    for p in doc["positions"]:
        assert set(p[engine_ql.NAME]) == set(p[engine_crr.NAME]) == set(TOLERANCES)
    assert {s["ticker"] for s in doc["stocks"]} == set(book.stocks)
    for s in doc["stocks"]:
        assert set(s[engine_ql.NAME]) == set(TOTAL_TOLERANCES)
    assert doc["book"][engine_ql.NAME] == ql_res.book
    assert doc["book"][engine_crr.NAME] == crr_res.book
