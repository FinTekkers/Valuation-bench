"""SOMA analyst templates (analyst track only, level 4): raw published files in, a report out.

The model gets real files as their publishers serve them and writes a desk report on the Federal
Reserve's System Open Market Account (SOMA) Treasury holdings:

- ``bonds.soma-position-report-analyst``: one week's holdings (a deterministic subset of 60-90
  CUSIPs across bills, notes and bonds, TIPS and FRNs), valued at that day's FedInvest prices:
  par, market value (with accrued interest), accrued interest, book DV01, market-value-weighted
  modified duration, market value per bucket, TIPS inflation compensation and a sample of
  per-CUSIP market values.
- ``bonds.soma-pnl-attribution-analyst``: two consecutive weeks (the same subset universe) and
  both days' prices; the change in market value split into price effect, accrual income,
  TIPS inflation accretion, run-off (maturities, at par), coupons received and purchases, with
  the definitions stated so that the residual is zero by construction.

Raw sources (frozen in ``valuation_bench/data/soma``, fetched once on 18 Dec 2026):

- NY Fed Markets API ``/api/soma/tsy/get/asof/<date>.json`` for 2026-11-10 (a Tuesday: Veterans
  Day week), 2026-11-18 and 2026-11-25: the feed FinTekkers' market-data-inputs ``soma.holdings``
  loads into the ledger. Tasks ship a subset of its rows, unchanged, in the same JSON shape.
- TreasuryDirect FedInvest ``securityprice.csv`` (the page's CSV FORMAT download) for the same
  dates: no header; CUSIP, security type, rate, maturity, call date, buy, sell, end of day.
  Shipped whole.
- BLS ``cu.data.1.AllItems`` rows for CUUR0000SA0 (CPI-U NSA) from 2024, with the header line,
  cut to the months published by the task's last date (BLS's missing October 2025 is kept).
- FiscalData ``auctions_query``: the original-issue record of each TIPS held (dated date,
  ``ref_cpi_on_dated_date``). Shipped for the TIPS in the task.
- TreasuryDirect TA_WS ``securities/auctioned`` (Bill): the 13-week bill auctions from 5 Oct 2026
  to the task's last date, the FRN index (FiscalData has no results after 13 Oct 2026).

Ground truth (``answers``): FinTekkers' pipeline. ledger-service Position/Search on the
"Federal Reserve SOMA Holdings" portfolio as of each week (par, MARKET_VALUE, ACCRUED_INTEREST,
MODIFIED_DURATION, INFLATION_COMPENSATION, valued by valuation-service at the stored FedInvest
prices), aggregated. Where the ledger has no usable value for a line (FRNs: no MARKET_VALUE; a
security in the week it is first bought: valued at par, or not at all) the line is valued by
valuation-service RunValuation directly at the file's price. ``check``: our own computation from
the raw files (act/act coupons, Newton yields, the CPI reference-index rule, the FRN daily
accrual), with QuantLib's schedule for the coupon dates in the P&L. Each line's route is in
``sources``. Replies are recorded to tests/fixtures/soma_pipeline.json (per week, per CUSIP of
the fixed universe) so tests run offline; VB_FINTEKKERS=live|record|replay as in fintekkers.py.

Pipeline facts found while building this (18 Dec 2026): Position/Search returns no DV01 for any
line and no MARKET_VALUE for FRNs; it values a security at 100 (or not at all) in the week it is
first bought; from 2 Dec it prices at FedInvest's end-of-day column (before: Sell), and 9 Dec and
16 Dec use stale or no prices; its TIPS INFLATION_COMPENSATION uses the as-of date's index ratio
while the NY Fed's published inflationCompensation uses the next business day's (T+1). The weeks used here are
the three where the ledger priced every other line at the file's Sell price.

Stated (report definitions): the valuation date (the as-of date itself: no settlement lag), the
price column (Sell), what market value includes, the DV01/duration aggregation and its bill
convention, the P&L buckets. Unstated (the model must know): reading the formats, act/act ICMA
semiannual accrual, that a TIPS's price and accrued apply to inflation-adjusted principal with
the 3-month-lag interpolated reference CPI (rounded as Treasury does), that an FRN accrues
daily at the 13-week bill high rate converted to a money-market yield plus the spread, and
which coupons fall in the week.
"""
from __future__ import annotations

import calendar
import gzip
import hashlib
import itertools
import json
import os
import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import cache
from pathlib import Path

import QuantLib as ql

from .. import fintekkers as fk
from ..core import DataFile, Instance, Output, Template, Tolerance, register
from .bonds import (
    Bond,
    Redraw,
    add_business_days,
    coupon_dates,
    iso,
    keep_distinct,
    qd,
    rel,
    retrying,
)
from .bonds_hard import SIFMA, frn_interest
from .chained import cpi_months, index_ratio

AREA = "bonds"
DATA = Path(__file__).resolve().parents[1] / "data" / "soma"
FIXTURE = fk.ROOT / "tests" / "fixtures" / "soma_pipeline.json"
WEEKS = (date(2026, 11, 10), date(2026, 11, 18), date(2026, 11, 25))
PAIRS = tuple(itertools.pairwise(WEEKS))
PORTFOLIO = "Federal Reserve SOMA Holdings"
SELL, EOD = 6, 7  # FedInvest CSV columns (5 is Buy)
KINDS = {"Bills": "bill", "NotesBonds": "nb", "TIPS": "tips", "FRNs": "frn"}
SHORT_DAYS = 31  # coupon securities this close to maturity stay out of the position report
LEDGER = "FinTekkers ledger-service Position/Search"


# ================================================================== raw files

def _read(name: str) -> bytes:
    p = DATA / name
    return gzip.decompress(p.read_bytes()) if p.suffix == ".gz" else p.read_bytes()


@cache
def feed(w: date) -> dict[str, dict]:
    """The NY Fed SOMA Treasury holdings rows for week `w`, by CUSIP (feed order kept)."""
    rows = json.loads(_read(f"tsy_asof_{iso(w)}.json.gz"))["soma"]["holdings"]
    return {r["cusip"]: r for r in rows}


def feed_text(w: date, cusips) -> str:
    keep = set(cusips)
    return json.dumps({"soma": {"holdings": [r for c, r in feed(w).items() if c in keep]}}, indent=1) + "\n"


def fedinvest_text(w: date) -> str:
    return _read(f"fedinvest_{iso(w)}.csv.gz").decode("latin-1")


def price_table(text: str) -> dict[str, list[str]]:
    """FedInvest securityprice.csv rows by CUSIP (no header; SELL and EOD are column indexes)."""
    return {r.split(",")[0]: r.split(",") for r in text.splitlines() if r.strip()}


@cache
def prices(w: date) -> dict[str, list[str]]:
    return price_table(fedinvest_text(w))


def _cpi_lines() -> list[str]:
    return _read("cu.data.1.AllItems.CUUR0000SA0").decode().split("\n")


def cpi_published(upto: date) -> list[tuple[int, int]]:
    """CPI months BLS had published by `upto` (each month's index comes out mid next month)."""
    out = []
    for line in _cpi_lines()[1:]:
        p = line.split("\t")
        if len(p) < 4 or p[2] == "M13":
            continue
        y, m = int(p[1]), int(p[2][1:])
        nxt = date(y + m // 12, m % 12 + 1, 15)
        if nxt <= upto:
            out.append((y, m))
    return out


@cache
def cpi() -> dict[tuple[int, int], float]:
    out = {}
    for line in _cpi_lines()[1:]:
        p = line.split("\t")
        if len(p) >= 4 and p[2].startswith("M") and p[2] != "M13" and p[3].strip() != "-":
            out[(int(p[1]), int(p[2][1:]))] = float(p[3])
    return out


def cpi_text(upto: date) -> str:
    lines = _cpi_lines()
    ok = set(cpi_published(upto))
    keep = [lines[0]] + [ln for ln in lines[1:] if ln.strip() and (int(ln.split("\t")[1]),
                                                                    int(ln.split("\t")[2][1:])) in ok]
    return "\n".join(keep) + "\n"


@cache
def tips_records() -> dict[str, dict]:
    return {r["cusip"]: r for r in json.loads(_read("fiscaldata_tips_original_issues.json.gz"))["data"]}


def tips_text(cusips) -> str:
    recs = [r for c, r in sorted(tips_records().items()) if c in set(cusips)]
    return json.dumps({"data": recs}, indent=1) + "\n"


@cache
def _ta_ws() -> list[dict]:
    return json.loads(_read("ta_ws_13week_bills.json.gz"))


def bill_auctions(upto: date) -> list[tuple[date, float, date, date]]:
    """(auction date, high discount rate %, bill issue, bill maturity) on or before `upto`."""
    out = []
    for r in _ta_ws():
        a = date.fromisoformat(r["competitiveAuctionCloseDate"][:10])
        if a <= upto and r["highRate"]:
            out.append((a, float(r["highRate"]), date.fromisoformat(r["issueDate"][:10]),
                        date.fromisoformat(r["maturityDate"][:10])))
    return sorted(out)


def ta_ws_text(upto: date) -> str:
    recs = [r for r in _ta_ws() if r["competitiveAuctionCloseDate"][:10] <= iso(upto)]
    return json.dumps(sorted(recs, key=lambda r: r["competitiveAuctionCloseDate"]), indent=1) + "\n"


# ================================================================== the line universe

def _h(c: str) -> str:
    return hashlib.sha256(c.encode()).hexdigest()


@cache
def universe() -> tuple[str, ...]:
    """The fixed CUSIP universe tasks sample from: every FRN, every line whose par changes between
    the weeks, and a hash-ordered slice of the rest (20 TIPS, 25 bills, 95 notes and bonds)."""
    allc: dict[str, str] = {}
    for w in WEEKS:
        for c, r in feed(w).items():
            allc[c] = r["securityType"]
    must = {c for c, t in allc.items() if t == "FRNs"}
    for a, b in PAIRS:
        fa, fb = feed(a), feed(b)
        must |= {c for c in set(fa) | set(fb) if c not in fa or c not in fb
                 or fa[c]["parValue"] != fb[c]["parValue"]}
    out = set(must)
    for t, n in (("TIPS", 20), ("Bills", 25), ("NotesBonds", 95)):
        rest = sorted((c for c, tt in allc.items() if tt == t and c not in must), key=_h)
        out |= set(rest[:n])
    return tuple(sorted(out))


# ================================================================== our own computation (check)

@dataclass(frozen=True)
class Conv:
    """How to value: the right way by default; the variants flip one switch each."""

    col: int = SELL
    settle_lag: int = 0  # business days after the as-of date
    ratio_lag: int = 0  # calendar days the TIPS index-ratio date is moved
    dirty: bool = True
    ratio: bool = True
    tips_ai_ratio: bool = True
    frn_accrued: bool = True
    fed_ic: bool = False  # index ratio from the feed's published inflationCompensation (T+1)
    at_par: bool = False  # par instead of market value


def kind(row: dict) -> str:
    return KINDS[row["securityType"]]


def frn_period(maturity: date, d: date) -> tuple[date, date]:
    cds = coupon_dates(maturity, 4, d)
    return cds[0], cds[1]


def own_line(w: date, row: dict, conv: Conv = Conv(), need_md: bool = True, px: dict | None = None,
             cpis: dict | None = None, base_cpi: float | None = None) -> dict:
    """Clean price, accrued per 100, index ratio, market value, accrued, modified duration and
    inflation compensation for one feed row, from the raw files. Another template's own files
    may stand in: `px` a price table (price_table), `cpis` CPI-U by (year, month) and
    `base_cpi` a TIPS's reference CPI on its dated date."""
    k, par = kind(row), float(row["parValue"])
    mat = date.fromisoformat(row["maturityDate"])
    settle = add_business_days(w, conv.settle_lag, SIFMA) if conv.settle_lag else w
    clean = float((prices(w) if px is None else px)[row["cusip"]][conv.col])
    a100, ratio, md = 0.0, 1.0, None
    if k == "bill":
        t = (mat - settle).days
        md = t / 365 * clean / 100
    elif k == "frn":
        start, end = frn_period(mat, settle)
        a100 = frn_interest(start, end, settle, bill_auctions(w), float(row["spread"]), SIFMA)
    else:
        b = Bond(float(row["coupon"]), mat, settle, "act/act-icma")
        a100 = b.accrued
        if need_md:
            md = b.risk(b.yield_from_clean(clean))["modified"]
        if k == "tips" and conv.ratio:
            if conv.fed_ic:
                ratio = 1 + float(row["inflationCompensation"]) / par
            else:
                base = (float(tips_records()[row["cusip"]]["ref_cpi_on_dated_date"]) if base_cpi is None
                        else base_cpi)
                ratio = index_ratio(settle + timedelta(conv.ratio_lag), cpi() if cpis is None else cpis, base)
    if k == "frn" and not conv.frn_accrued:
        a100 = 0.0
    if not conv.dirty:
        a100 = 0.0
    ai_ratio = ratio if (k != "tips" or conv.tips_ai_ratio) else 1.0
    mv = par * (clean * ratio + a100 * ai_ratio) / 100
    if conv.at_par:
        mv = par
    return {"kind": k, "par": par, "clean": clean, "a100": a100, "ratio": ratio, "mv": mv,
            "ai": par * a100 * ai_ratio / 100, "md": md, "ic": par * (ratio - 1)}


# ================================================================== FinTekkers pipeline (answers)

def _ledger_addr() -> str:
    return os.environ.get("VB_LEDGER_ADDR", "127.0.0.1:8082")


def _ledger_positions(w: date) -> dict[str, dict]:
    """Position/Search on the SOMA portfolio as of the end of `w` (UTC): measures per CUSIP."""
    import grpc
    from fintekkers.models.position.field_pb2 import FieldProto
    from fintekkers.models.position.measure_pb2 import MeasureProto as M
    from fintekkers.models.position.position_filter_pb2 import PositionFilterProto
    from fintekkers.models.position.position_pb2 import DEFAULT_VIEW, TRANSACTION
    from fintekkers.models.position.position_util_pb2 import (
        EQUALS,
        LESS_THAN_OR_EQUALS,
        FieldMapEntry,
    )
    from fintekkers.models.security.identifier.identifier_pb2 import IdentifierProto
    from fintekkers.models.util.local_timestamp_pb2 import LocalTimestampProto
    from fintekkers.models.util.object_type_pb2 import ObjectTypeProto
    from fintekkers.requests.portfolio.query_portfolio_request_pb2 import QueryPortfolioRequestProto
    from fintekkers.requests.position.query_position_request_pb2 import QueryPositionRequestProto
    from fintekkers.services.portfolio_service.portfolio_service_pb2_grpc import PortfolioStub
    from fintekkers.services.position_service.position_service_pb2_grpc import PositionStub
    from fintekkers.wrappers.models.util.serialization import ProtoSerializationUtil as S
    from fintekkers.wrappers.util.object_types import stamp
    from google.protobuf.any_pb2 import Any
    from google.protobuf.timestamp_pb2 import Timestamp
    from google.protobuf.wrappers_pb2 import StringValue

    def entry(field, value, op):
        packed = Any()
        packed.Pack(value)
        return FieldMapEntry(field=field, field_value_packed=packed, operator=op)

    channel = grpc.insecure_channel(_ledger_addr())
    try:
        preq = stamp(QueryPortfolioRequestProto(
            search_portfolio_input=stamp(PositionFilterProto(filters=[
                entry(FieldProto.PORTFOLIO_NAME, StringValue(value=PORTFOLIO), EQUALS)]),
                ObjectTypeProto.OBJECT_TYPE_POSITION_FILTER),
            as_of=S.serialize(datetime.now())), ObjectTypeProto.OBJECT_TYPE_QUERY_PORTFOLIO_REQUEST)
        found = [p for r in PortfolioStub(channel).Search(preq, timeout=60) for p in r.portfolio_response
                 if p.portfolio_name == PORTFOLIO]
        if not found:
            raise fk.ServiceError(f"no portfolio {PORTFOLIO!r} in the ledger")
        eod = LocalTimestampProto(timestamp=Timestamp(seconds=calendar.timegm(
            datetime(w.year, w.month, w.day, 23, 59, 59).timetuple())), time_zone="UTC")
        req = stamp(QueryPositionRequestProto(
            position_type=TRANSACTION, position_view=DEFAULT_VIEW,
            fields=[FieldProto.IDENTIFIER, FieldProto.PRODUCT_TYPE],
            measures=[M.DIRECTED_QUANTITY, M.MARKET_VALUE, M.ACCRUED_INTEREST, M.MODIFIED_DURATION,
                      M.INFLATION_COMPENSATION, M.DV01],
            filter_fields=stamp(PositionFilterProto(filters=[
                entry(FieldProto.PORTFOLIO_ID, found[0].uuid, EQUALS),
                entry(FieldProto.TRADE_DATE, S.serialize(w), LESS_THAN_OR_EQUALS)]),
                ObjectTypeProto.OBJECT_TYPE_POSITION_FILTER),
            as_of=eod), ObjectTypeProto.OBJECT_TYPE_QUERY_POSITION_REQUEST)
        out = {}
        for resp in PositionStub(channel).Search(req, timeout=600):
            for pos in resp.positions:
                ident = IdentifierProto()
                for f in pos.fields:
                    if f.field == FieldProto.IDENTIFIER:
                        f.field_value_packed.Unpack(ident)
                out[ident.identifier_value] = {
                    M.Name(m.measure): float(S.deserialize(m.measure_decimal_value)) for m in pos.measures
                    if m.measure_decimal_value.ListFields()}
        return out
    finally:
        channel.close()


def _vs_request(w: date, row: dict, clean: float) -> dict:
    k, mat = kind(row), date.fromisoformat(row["maturityDate"])
    req = {"maturity_date": row["maturityDate"], "settlement": iso(w), "clean_price": clean,
           "face": float(row["parValue"]),
           "measures": ["MARKET_VALUE", "ACCRUED_INTEREST", "MODIFIED_DURATION"]}
    if k == "bill":
        req.update(product_type="TBILL", issue_date=iso(w - timedelta(7)))
    elif k == "frn":
        req.update(product_type="TREASURY_FRN", frequency=4, issue_date=iso(frn_period(mat, w)[0]),
                   spread_bps=round(float(row["spread"]) * 100, 6),
                   fixings=[[iso(a), r, iso(i), iso(m)] for a, r, i, m in bill_auctions(w)])
    else:
        bond = prices(w)[row["cusip"]][1].endswith("BOND")
        req.update(coupon=float(row["coupon"]), frequency=2, day_count="ACT_ACT_ICMA",
                   product_type="TREASURY_BOND" if bond else "TREASURY_NOTE",
                   issue_date=iso(coupon_dates(mat, 2, w)[0]))
        if k == "tips":
            rec = tips_records()[row["cusip"]]
            req.update(product_type="TIPS", issue_date=rec["dated_date"], base_cpi=float(rec["ref_cpi_on_dated_date"]),
                       cpi=[[y, m, cpi()[(y, m)]] for y, m in cpi_months(w)])
            req["measures"] = req["measures"] + ["INFLATION_COMPENSATION"]
    return req


def _pipeline_live(w: date) -> dict[str, list]:
    """[par, mv, ai, md|None, ic, route] per universe CUSIP held in week `w`. Route "L": the
    ledger's own measures (its price is the file's Sell price); "V": valuation-service at the
    file's Sell price because the ledger had none or a different one."""
    led = _ledger_positions(w)
    out = {}
    for c in universe():
        row = feed(w).get(c)
        if row is None:
            continue
        par = float(row["parValue"])
        sell = float(prices(w)[c][SELL])
        m = led.get(c, {})
        if m.get("DIRECTED_QUANTITY") != par:
            raise fk.ServiceError(f"{w} {c}: ledger par {m.get('DIRECTED_QUANTITY')} != feed {par}")
        ok = "MARKET_VALUE" in m and "ACCRUED_INTEREST" in m
        if ok:
            ratio = 1 + m.get("INFLATION_COMPENSATION", 0.0) / par
            implied = (m["MARKET_VALUE"] - m["ACCRUED_INTEREST"]) / (par * ratio) * 100
            ok = abs(implied - sell) < 5e-7 and (kind(row) == "frn" or "MODIFIED_DURATION" in m)
        if ok:
            out[c] = [par, m["MARKET_VALUE"], m["ACCRUED_INTEREST"], m.get("MODIFIED_DURATION"),
                      m.get("INFLATION_COMPENSATION", 0.0), "L"]
            continue
        r = fk._call(_vs_request(w, row, sell))["measures"]
        if "MARKET_VALUE" not in r:
            raise fk.ServiceError(f"{w} {c}: valuation-service returned no MARKET_VALUE: {r}")
        out[c] = [par, r["MARKET_VALUE"], r["ACCRUED_INTEREST"], r.get("MODIFIED_DURATION"),
                  r.get("INFLATION_COMPENSATION", 0.0), "V"]
    return out


@cache
def pipeline(w: date) -> dict[str, list]:
    m = fk.mode()
    if m == "replay":
        data = json.loads(FIXTURE.read_text()) if FIXTURE.exists() else {}
        if iso(w) not in data:
            raise fk.NotRecorded(f"no recorded SOMA pipeline for {w} in {FIXTURE}")
        return data[iso(w)]
    if m not in ("live", "record"):
        raise ValueError(f"VB_FINTEKKERS must be live, record or replay, not {m!r}")
    out = _pipeline_live(w)
    if m == "record":
        data = json.loads(FIXTURE.read_text()) if FIXTURE.exists() else {}
        data[iso(w)] = {c: [v[0], round(v[1], 2), round(v[2], 6), None if v[3] is None else round(v[3], 12),
                            round(v[4], 6), v[5]] for c, v in sorted(out.items())}
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(json.dumps(dict(sorted(data.items())), separators=(",", ":")) + "\n")
        return data[iso(w)]
    return out


def route_note(lines: dict[str, list]) -> str:
    v = sorted(c for c, x in lines.items() if x[5] == "V")
    return (f"{len(lines) - len(v)} lines from {LEDGER} measures; " +
            (f"{len(v)} valued by {fk.SERVICE} at the file's Sell price ({', '.join(v)})" if v
             else "none needed valuation-service directly"))


# ================================================================== shared task text

FEED_DESC = ("NY Fed SOMA Treasury holdings as of {d}, as served by markets.newyorkfed.org "
             "/api/soma/tsy/get/asof/{d}.json (a subset of the CUSIPs held, rows unchanged)")
FI_DESC = ("TreasuryDirect FedInvest security prices for {d} (securityprice.csv as downloaded; no header: "
           "CUSIP, security type, rate, maturity date, call date, buy, sell, end of day)")
CPI_DESC = "BLS CPI-U, U.S. city average, all items, not seasonally adjusted: series CUUR0000SA0 rows of cu.data.1.AllItems"
TIPS_DESC = ("FiscalData Treasury auctions (auctions_query) original-issue records of the TIPS in the "
             "holdings file(s)")
TAWS_DESC = "TreasuryDirect TA_WS securities/auctioned records for 13-week bill auctions from October 2026"


def common_files(last: date, cusips) -> list[DataFile]:
    tips = [c for c in cusips if c in tips_records()]
    return [DataFile("cu.data.1.AllItems.CUUR0000SA0.txt", cpi_text(last), CPI_DESC),
            DataFile("fiscaldata_tips_auctions.json", tips_text(tips), TIPS_DESC),
            DataFile("ta_ws_13week_bills.json", ta_ws_text(last), TAWS_DESC)]


DEFS = ("Value everything as of the as-of date itself: accrued interest and TIPS index ratios to that "
        "date, no settlement lag, at FedInvest's Sell price (a clean price per 100; a TIPS's real price). "
        "Market value = clean price plus accrued interest, on inflation-adjusted principal for a TIPS. ")


def pick(rng: random.Random, pool: list[str], n: int) -> list[str]:
    return rng.sample(sorted(pool), min(n, len(pool)))


# ================================================================== 1. position report

def position_outputs(sample: list[str]) -> list[Output]:
    outs = [
        Output("total_par", "USD", Tolerance("absolute", 1.0),
               "sum of par (face) of all holdings, before any inflation adjustment"),
        Output("total_market_value", "USD", rel(1e-6), "sum of market values (with accrued interest)"),
        Output("total_accrued_interest", "USD", rel(1e-6),
               "sum of accrued interest (on inflation-adjusted principal for TIPS)"),
        Output("book_dv01", "USD per bp", rel(1e-4),
               "sum over all holdings except FRNs of modified duration x market value x 0.0001"),
        Output("mv_weighted_modified_duration", "years", Tolerance("absolute", 0.0005),
               "market-value-weighted average modified duration of all holdings except FRNs"),
        Output("market_value_bills", "USD", rel(1e-6), "market value of the Treasury bills"),
        Output("market_value_notes_bonds", "USD", rel(1e-6), "market value of the nominal notes and bonds"),
        Output("market_value_tips", "USD", rel(1e-6), "market value of the TIPS"),
        Output("market_value_frns", "USD", rel(1e-6), "market value of the floating rate notes"),
        Output("tips_inflation_compensation", "USD", rel(1e-6),
               "sum over TIPS of par x (index ratio - 1)"),
    ]
    outs += [Output(f"mv_{c}", "USD", rel(1e-6), f"market value of CUSIP {c}") for c in sample]
    return outs


BUCKET = {"bill": "market_value_bills", "nb": "market_value_notes_bonds", "tips": "market_value_tips",
          "frn": "market_value_frns"}


def report(lines: dict[str, dict], sample: list[str]) -> dict[str, float]:
    """The report from per-line {kind, par, mv, ai, md, ic}."""
    out = {"total_par": 0.0, "total_market_value": 0.0, "total_accrued_interest": 0.0,
           "tips_inflation_compensation": 0.0, **{b: 0.0 for b in BUCKET.values()}}
    dur_mv = dur_w = 0.0
    for x in lines.values():
        out["total_par"] += x["par"]
        out["total_market_value"] += x["mv"]
        out["total_accrued_interest"] += x["ai"]
        out[BUCKET[x["kind"]]] += x["mv"]
        if x["kind"] == "tips":
            out["tips_inflation_compensation"] += x["ic"]
        if x["kind"] != "frn":
            dur_mv += x["mv"]
            dur_w += x["md"] * x["mv"]
    out["book_dv01"] = dur_w * 1e-4
    out["mv_weighted_modified_duration"] = dur_w / dur_mv
    for c in sample:
        out[f"mv_{c}"] = lines[c]["mv"]
    return out


def pipeline_lines(w: date, cusips) -> dict[str, dict]:
    p = pipeline(w)
    out = {}
    for c in cusips:
        par, mv, ai, md, ic, _ = p[c]
        out[c] = {"kind": kind(feed(w)[c]), "par": par, "mv": mv, "ai": ai, "md": md, "ic": ic}
    return out


def build_position(rng: random.Random, iid: str) -> Instance:
    w = rng.choice(WEEKS)
    f = feed(w)
    pool = {k: [] for k in KINDS.values()}
    for c in universe():
        if c in f:
            k = kind(f[c])
            if k in ("nb", "tips") and (date.fromisoformat(f[c]["maturityDate"]) - w).days <= SHORT_DAYS:
                continue
            pool[k].append(c)
    chosen = (pick(rng, pool["bill"], rng.randint(12, 18)) + pick(rng, pool["nb"], rng.randint(38, 55)) +
              pick(rng, pool["tips"], rng.randint(8, 12)) + pick(rng, pool["frn"], rng.randint(2, 4)))
    chosen = [c for c in f if c in set(chosen)]  # feed order
    by = {k: [c for c in chosen if kind(f[c]) == k] for k in KINDS.values()}
    sample = [rng.choice(by["tips"]), rng.choice(by["frn"]), rng.choice(by["bill"])]
    sample += rng.sample([c for c in by["nb"]], 3)
    rng.shuffle(sample)
    outputs = position_outputs(sample)

    answers = report(pipeline_lines(w, chosen), sample)

    def own(conv: Conv = Conv()) -> dict[str, float]:
        return report({c: own_line(w, f[c], conv) for c in chosen}, sample)
    check = own()
    variants = {
        "clean-not-dirty": own(Conv(dirty=False)),
        "ignore-index-ratio": own(Conv(ratio=False)),
        "tips-accrued-unadjusted": own(Conv(tips_ai_ratio=False)),
        "par-not-market-value": own(Conv(at_par=True)),
        "eod-price-column": own(Conv(col=EOD)),
        "settle-t+1": own(Conv(settle_lag=1)),
        "fed-published-inflation-compensation": own(Conv(fed_ic=True)),
        "frn-no-accrued": own(Conv(frn_accrued=False)),
    }
    feed_name, fi_name = f"soma_tsy_asof_{iso(w)}.json", f"fedinvest_securityprice_{iso(w)}.csv"
    files = [DataFile(feed_name, feed_text(w, chosen), FEED_DESC.format(d=iso(w))),
             DataFile(fi_name, fedinvest_text(w), FI_DESC.format(d=iso(w)))] + common_files(w, chosen)
    question = (
        f"You cover the Federal Reserve's System Open Market Account (SOMA). The file {feed_name} holds "
        f"{len(chosen)} of SOMA's Treasury holdings as published for {iso(w)}; treat them as the whole book. "
        f"Write the position report for that date from the raw files. {DEFS}"
        "Book DV01 and the market-value-weighted modified duration cover every holding except the FRNs; "
        "a coupon security's modified duration is with respect to its semiannual yield to maturity "
        "(the real yield for a TIPS) at that price, a bill's is (d/365)/(1 + y d/365) where y is its "
        "simple actual/365 yield and d the days to maturity. Report total_par, total_market_value, "
        "total_accrued_interest, book_dv01, mv_weighted_modified_duration, the market value of each "
        "bucket (market_value_bills, market_value_notes_bonds, market_value_tips, market_value_frns), "
        "tips_inflation_compensation (par x (index ratio - 1) summed over the TIPS) and the market value "
        f"of CUSIPs {', '.join(sample)} as mv_<CUSIP>.")
    return Instance(
        iid, AREA, 4, "bonds.soma-position-report-analyst",
        instrument={"portfolio": "Federal Reserve SOMA: Treasury bills, notes and bonds, TIPS and FRNs",
                    "holdings_file": feed_name, "lines": len(chosen)},
        market={"as_of_date": iso(w), "price_file": fi_name, "price_column": "Sell",
                "valuation_date": iso(w)},
        question=question, outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[f"answers: {LEDGER} as of {iso(w)} on the {PORTFOLIO!r} portfolio, aggregated: "
                 + route_note({c: pipeline(w)[c] for c in chosen}),
                 ("check: own computation from the raw files (act/act ICMA accrual, Newton yield and modified "
                  "duration, 3-month-lag interpolated reference CPI with Treasury rounding, FRN daily accrual "
                  "at the 13-week bill money-market yield plus spread)")],
        tracks=["analyst"], files=files)


# ================================================================== 2. P&L attribution

def coupon_in(mat: date, coupon: float, a: date, b: date) -> float:
    """Coupon per 100 scheduled in (a, b] (semiannual, unadjusted)."""
    return sum(coupon / 2 for d in coupon_dates(mat, 2, a)[1:] if a < d <= b)


def ql_coupon_in(mat: date, coupon: float, a: date, b: date) -> float:
    """Check: QuantLib backward schedule from maturity, coupons dated in (a, b]."""
    eom = mat.day == calendar.monthrange(mat.year, mat.month)[1]
    sch = ql.Schedule(qd(a - timedelta(200)), qd(mat), ql.Period(ql.Semiannual), ql.NullCalendar(),
                      ql.Unadjusted, ql.Unadjusted, ql.DateGeneration.Backward, eom)
    n = sum(1 for i in range(1, len(sch)) if qd(a) < sch[i] <= qd(b))
    return n * coupon / 2


def attribution(w1: date, w2: date, l1: dict[str, dict], l2: dict[str, dict], coupon_fn,
                runoff_at_market=False, purchases_at_par=False, coupon_added_back=True) -> dict:
    """The P&L buckets from per-line {kind, par, clean, a100, ratio, mv} on both weeks."""
    out = dict.fromkeys(("price_effect", "accrual_income", "inflation_accretion", "coupons_received",
                         "runoff", "purchases"), 0.0)
    out["market_value_start"] = sum(x["mv"] for x in l1.values())
    out["market_value_end"] = sum(x["mv"] for x in l2.values())
    per_line = {}
    for c in sorted(set(l1) | set(l2)):
        x1, x2 = l1.get(c), l2.get(c)
        row = feed(w1).get(c) or feed(w2)[c]
        mat = date.fromisoformat(row["maturityDate"])
        cpn = float(row["coupon"]) if row["coupon"] else 0.0
        if x2 is None:  # matured
            if not (w1 < mat <= w2):
                raise Redraw(f"{c} left the book without maturing")
            q, r1 = x1["par"], x1["ratio"]
            cc = coupon_fn(mat, cpn, w1, w2) if x1["kind"] in ("nb", "tips") else 0.0
            if runoff_at_market:
                out["runoff"] += x1["mv"]
                per_line[c] = 0.0
                continue
            pe = q * r1 * (100 - x1["clean"]) / 100
            out["price_effect"] += pe
            out["accrual_income"] += q * r1 * ((cc if coupon_added_back else 0) - x1["a100"]) / 100
            out["coupons_received"] += q * r1 * cc / 100 if coupon_added_back else 0.0
            out["runoff"] += q
            per_line[c] = pe
            continue
        q1 = x1["par"] if x1 else 0.0
        if x2["par"] < q1:
            raise Redraw(f"{c} par fell without maturing")
        if x2["par"] > q1:
            dq = x2["par"] - q1
            out["purchases"] += dq if purchases_at_par else dq * x2["mv"] / x2["par"]
        if not x1:
            continue
        q, r1, r2 = q1, x1["ratio"], x2["ratio"]
        cc = coupon_fn(mat, cpn, w1, w2) if x1["kind"] in ("nb", "tips") else 0.0
        pe = q * r1 * (x2["clean"] - x1["clean"]) / 100
        per_line[c] = pe
        out["price_effect"] += pe
        out["accrual_income"] += q * r1 * (x2["a100"] - x1["a100"] + (cc if coupon_added_back else 0)) / 100
        out["coupons_received"] += q * r1 * cc / 100 if coupon_added_back else 0.0
        out["inflation_accretion"] += q * (r2 - r1) * (x2["clean"] + x2["a100"]) / 100
    out["change_in_market_value"] = out["market_value_end"] - out["market_value_start"]
    out["residual"] = out["change_in_market_value"] - (
        out["price_effect"] + out["accrual_income"] + out["inflation_accretion"] + out["purchases"]
        - out["runoff"] - out["coupons_received"])
    out["per_line"] = per_line
    return out


def pipeline_pnl_lines(w: date, cusips) -> dict[str, dict]:
    """Per-line price, accrued and index ratio implied by the pipeline's measures."""
    p, out = pipeline(w), {}
    for c in cusips:
        if c not in feed(w):
            continue
        par, mv, ai, _, ic, _ = p[c]
        ratio = 1 + ic / par
        a100 = ai / (par * ratio) * 100
        out[c] = {"kind": kind(feed(w)[c]), "par": par, "mv": mv, "ratio": ratio, "a100": a100,
                  "clean": mv / (par * ratio) * 100 - a100}
    return out


def own_pnl_lines(w: date, cusips, conv: Conv = Conv()) -> dict[str, dict]:
    return {c: own_line(w, feed(w)[c], conv, need_md=False) for c in cusips if c in feed(w)}


PNL_KEYS = ("market_value_start", "market_value_end", "change_in_market_value", "price_effect",
            "accrual_income", "inflation_accretion", "coupons_received", "runoff", "purchases", "residual")


def pnl_outputs(sample: list[str]) -> list[Output]:
    money = rel(1e-6)
    comp = Tolerance("relative", 1e-5, floor=10.0)
    outs = [
        Output("market_value_start", "USD", money, "market value of the first file's holdings"),
        Output("market_value_end", "USD", money, "market value of the second file's holdings"),
        Output("change_in_market_value", "USD", Tolerance("relative", 1e-5, floor=1000.0),
               "market_value_end - market_value_start"),
        Output("price_effect", "USD", comp, "price effect, as defined"),
        Output("accrual_income", "USD", comp, "accrual (coupon interest) income, as defined"),
        Output("inflation_accretion", "USD", comp, "TIPS inflation accretion, as defined"),
        Output("coupons_received", "USD", comp, "coupons paid to SOMA in the week, as defined (positive)"),
        Output("runoff", "USD", Tolerance("absolute", 1.0), "par of the holdings that matured (positive)"),
        Output("purchases", "USD", money, "market value of par added, as defined"),
        Output("residual", "USD", Tolerance("absolute", 1.0), "change_in_market_value minus the attribution"),
    ]
    outs += [Output(f"price_effect_{c}", "USD", comp, f"price effect of CUSIP {c}") for c in sample]
    return outs


def pnl_answers(att: dict, sample: list[str]) -> dict[str, float]:
    out = {k: att[k] for k in PNL_KEYS}
    out.update({f"price_effect_{c}": att["per_line"][c] for c in sample})
    return out


def build_pnl(rng: random.Random, iid: str) -> Instance:
    w1, w2 = rng.choice(PAIRS)
    f1, f2 = feed(w1), feed(w2)
    held = [c for c in universe() if c in f1 or c in f2]
    matured = [c for c in held if c not in f2]
    added = [c for c in held if c in f2 and (c not in f1 or f2[c]["parValue"] != f1[c]["parValue"])]
    rest = {k: [c for c in held if c not in matured and c not in added and kind(f1.get(c) or f2[c]) == k]
            for k in KINDS.values()}
    chosen = set(pick(rng, matured, rng.randint(2, 4)) + pick(rng, added, rng.randint(3, 6)))
    chosen |= set(pick(rng, rest["bill"], rng.randint(8, 14)) + pick(rng, rest["nb"], rng.randint(30, 45)) +
                  pick(rng, rest["tips"], rng.randint(6, 10)) + pick(rng, rest["frn"], rng.randint(2, 3)))
    att = attribution(w1, w2, pipeline_pnl_lines(w1, chosen), pipeline_pnl_lines(w2, chosen), coupon_in)
    moved = {c for c, pe in att["per_line"].items() if abs(pe) > 1e5}

    def pool(test) -> list[str]:
        return sorted(c for c in moved if test(c))
    cont = [c for c in chosen if c in f1 and c in f2]
    tips = pool(lambda c: c in cont and kind(f1[c]) == "tips")
    # a note that paid a coupon in the week, when any did (none pay between 18 and 25 November)
    payers = pool(lambda c: c in cont and kind(f1[c]) == "nb"
                  and coupon_in(date.fromisoformat(f1[c]["maturityDate"]), 1, w1, w2)) or \
        pool(lambda c: c in cont and kind(f1[c]) == "nb")
    if not tips or not payers:
        raise Redraw("no TIPS or note with a price move")
    sample = [rng.choice(tips), rng.choice(payers)]
    sample += rng.sample(pool(lambda c: c in cont and c not in sample and kind(f1[c]) in ("nb", "bill")), 2)
    gone = pool(lambda c: c not in f2)
    sample += [rng.choice(gone)] if gone else []
    rng.shuffle(sample)
    outputs = pnl_outputs(sample)

    answers = pnl_answers(att, sample)

    def own(conv: Conv = Conv(), **kw) -> dict[str, float]:
        return pnl_answers(attribution(w1, w2, own_pnl_lines(w1, chosen, conv), own_pnl_lines(w2, chosen, conv),
                                       kw.pop("coupon_fn", ql_coupon_in), **kw), sample)
    check = own()
    variants = {
        "clean-not-dirty": own(Conv(dirty=False)),
        "ignore-index-ratio": own(Conv(ratio=False)),
        "eod-price-column": own(Conv(col=EOD)),
        "settle-t+1": own(Conv(settle_lag=1)),
        "fed-published-inflation-compensation": own(Conv(fed_ic=True)),
        "runoff-at-market-value": own(runoff_at_market=True),
        "purchases-at-par": own(purchases_at_par=True),
        "coupon-not-added-back": own(coupon_added_back=False),
    }
    for v in variants.values():  # a wrong convention would not give a zero residual by luck
        v.pop("residual", None)
    files = []
    for w in (w1, w2):
        files.append(DataFile(f"soma_tsy_asof_{iso(w)}.json", feed_text(w, chosen), FEED_DESC.format(d=iso(w))))
    for w in (w1, w2):
        files.append(DataFile(f"fedinvest_securityprice_{iso(w)}.csv", fedinvest_text(w), FI_DESC.format(d=iso(w))))
    files += common_files(w2, chosen)
    question = (
        f"You cover the Federal Reserve's System Open Market Account (SOMA). The files soma_tsy_asof_{iso(w1)}.json "
        f"and soma_tsy_asof_{iso(w2)}.json hold the same universe of {len(chosen)} CUSIPs from SOMA's published "
        "Treasury holdings on two consecutive report dates (a CUSIP absent from a file is not held then); treat "
        f"them as the whole book. Attribute the change in market value from {iso(w1)} to {iso(w2)}. {DEFS}"
        "For each CUSIP let P be the clean price, A the accrued interest per 100 (bills: 0) and R the index ratio "
        "(1 except TIPS), at each date (subscripts 1, 2), q1 and q2 its par, and C the coupon per 100 whose "
        "scheduled (unadjusted) payment date falls after the first date and on or before the second. "
        "Held on both dates, with q = q1: price_effect = q R1 (P2 - P1)/100, accrual_income = q R1 (A2 - A1 + C)/100, "
        "inflation_accretion = q (R2 - R1)(P2 + A2)/100, coupons_received = q R1 C/100. Matured between the dates "
        "(held on the first date only): price_effect = q1 R1 (100 - P1)/100, accrual_income = q1 R1 (C - A1)/100, "
        "coupons_received = q1 R1 C/100, runoff = q1 (redeemed at par). Purchases: for par added (q2 > q1, "
        "including new CUSIPs with q1 = 0), purchases = (q2 - q1) R2 (P2 + A2)/100. Sum each bucket over the "
        "CUSIPs; then change_in_market_value = price_effect + accrual_income + inflation_accretion + purchases "
        "- runoff - coupons_received, and residual is change_in_market_value minus that sum. Report "
        "market_value_start, market_value_end, change_in_market_value, price_effect, accrual_income, "
        "inflation_accretion, coupons_received, runoff, purchases, residual, and the price effect of CUSIPs "
        f"{', '.join(sample)} as price_effect_<CUSIP>.")
    return Instance(
        iid, AREA, 4, "bonds.soma-pnl-attribution-analyst",
        instrument={"portfolio": "Federal Reserve SOMA: Treasury bills, notes and bonds, TIPS and FRNs",
                    "holdings_files": [f"soma_tsy_asof_{iso(w1)}.json", f"soma_tsy_asof_{iso(w2)}.json"],
                    "universe_cusips": len(chosen)},
        market={"start_date": iso(w1), "end_date": iso(w2), "price_column": "Sell",
                "price_files": [f"fedinvest_securityprice_{iso(w1)}.csv", f"fedinvest_securityprice_{iso(w2)}.csv"]},
        question=question, outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[f"answers: {LEDGER} as of {iso(w1)} and {iso(w2)} on the {PORTFOLIO!r} portfolio (prices, accrued "
                 "and index ratios implied by MARKET_VALUE, ACCRUED_INTEREST and INFLATION_COMPENSATION), "
                 f"bucketed; {iso(w1)}: " + route_note({c: pipeline(w1)[c] for c in chosen if c in f1})
                 + f"; {iso(w2)}: " + route_note({c: pipeline(w2)[c] for c in chosen if c in f2})
                 + "; coupon dates from the maturity-anchored semiannual schedule",
                 "check: own computation from the raw files; coupon dates from a QuantLib backward schedule"],
        tracks=["analyst"], files=files)


register(Template("bonds.soma-position-report-analyst", AREA, 4, retrying(build_position),
                  "SOMA position report from the NY Fed feed, FedInvest prices, CPI and auction files"))
register(Template("bonds.soma-pnl-attribution-analyst", AREA, 4, retrying(build_pnl),
                  "SOMA weekly P&L attribution from two NY Fed feeds and FedInvest prices"))
