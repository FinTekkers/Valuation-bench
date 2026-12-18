"""Chained, multi-instrument bond templates (v0.2): several FinTekkers measures, then arithmetic.

Every answer is a chain of valuation-service measures (MARKET_VALUE, DV01, MODIFIED_DURATION,
DIRTY_PRICE, YIELD_TO_MATURITY, REAL_YIELD, INDEX_RATIO, INFLATION_COMPENSATION,
ADJUSTED_COST_BASIS, TAX_PROFIT_LOSS) combined by arithmetic; every ``check`` is QuantLib or our
own independent code. Where a task gives a yield, our street-convention price at that yield is
sent to the service and its YIELD_TO_MATURITY must give the yield back (as in
``bonds.price-from-yield``).

As in ``bonds_hard``, tasks give the data a practitioner has (prices or yields, coupons, dates,
a CPI table, a trade blotter) and leave the market's conventions unstated:

- ``bonds.portfolio-risk-chained`` (4): a 4-6 line book (Treasury notes/bonds, a TIPS, a
  corporate bond, a T-bill, at least one short) as a raw position blotter with Treasury prices
  often in 32nds and the bill at its discount rate. Unstated: act/act vs 30/360, that a TIPS's
  value and DV01 scale by the index ratio (3-month-lag interpolated reference CPI, Appendix B
  rounding), how a bill's discount rate becomes a price, and that the duration weights are
  signed full (dirty) values.
- ``bonds.treasury-hedge-chained`` (3): DV01 hedge of a corporate bond with a Treasury note, the
  convexity residual of a parallel move by full revaluation, the unhedged spread risk and CS01.
  The spread is defined in the task (a contract, not a convention); day counts are unstated.
- ``bonds.lot-tax-pnl-chained`` (4): a trade blotter (two premium buys, a coupon, a partial
  sale). Unstated: regular (T+1) settlement on the US bond-market calendar, that §171 premium is
  amortised at each lot's constant yield to cost and ratably by day within an accrual period
  (Treas. Reg. §1.171-2, §1.1272-1(b)(1)(iv); owner ruling), FIFO relief, that proceeds are
  clean (accrued interest is interest income).
- ``bonds.tips-breakeven-chained`` (3): TIPS and a nominal note of similar maturity; real
  yield, nominal yield, breakeven, and the inflation compensation earned over a holding period.
  Unstated: the reference-CPI rule and rounding, that the real yield is solved on the real
  (unadjusted) price.

Draws avoid month-end maturities (Treasuries and TIPS mature on the 15th, corporates on days
1-27) and stay inside the valuation-service US_SIFMA calendar (2020-2028).
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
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
    coupon_8ths,
    coupon_dates,
    frac_str,
    iso,
    keep_distinct,
    np_busday,
    qd,
    ql_bond,
    ql_risk,
    ql_yield,
    rand_date,
    ref_cpi,
    rel,
    retrying,
    round_half_up,
    to_32nds,
)
from .bonds_hard import SIFMA, ambiguous_days, bond_holidays, vs_value

AREA = "bonds"
VS = fk.SERVICE
FIRST_SETTLE = date(2025, 1, 6)
VS_DC = {"act/act-icma": "ACT_ACT_ICMA", "30/360-us": "THIRTY_360_US"}
TENORS = (2, 3, 5, 7, 10, 20, 30)


# ------------------------------------------------------------------ securities

@dataclass
class Sec:
    """One security. kind: note | bond | tips | corp | bill."""

    kind: str
    coupon: float  # percent (0 for a bill)
    maturity: date
    issue: date  # issue / dated date
    dc: str = "act/act-icma"
    issuer: str = ""
    base_cpi: float = 0.0  # TIPS: reference CPI on the dated date
    weeks: int = 0  # bill: original term

    @property
    def product(self) -> str:
        return {"note": "TREASURY_NOTE", "bond": "TREASURY_BOND", "tips": "TIPS", "corp": "CORP_BOND",
                "bill": "TBILL"}[self.kind]

    @property
    def label(self) -> str:
        if self.kind == "tips":
            return "US Treasury Inflation-Protected Security (TIPS)"
        if self.kind == "bill":
            return f"US Treasury bill ({self.weeks}-week)"
        if self.kind == "corp":
            return f"US corporate bond, {self.issuer}, senior unsecured, fixed coupon, non-callable"
        return f"US Treasury {self.kind}"

    @property
    def ticker(self) -> str:
        m = self.maturity.strftime("%m/%d/%y")
        if self.kind == "bill":
            return f"B 0 {m}"
        if self.kind == "tips":
            return f"TII {frac_str(self.coupon)} {m}"
        if self.kind == "corp":
            return f"{self.issuer.split()[0].upper()[:4]} {self.coupon:g} {m}"
        return f"T {frac_str(self.coupon)} {m}"

    def master(self) -> dict:
        d = {"security": self.ticker, "type": self.label}
        if self.kind == "bill":
            d.update(issue_date=iso(self.issue), maturity_date=iso(self.maturity))
            return d
        d["coupon_rate_pct"] = self.coupon
        d["dated_date" if self.kind == "tips" else "issue_date"] = iso(self.issue)
        d["maturity_date"] = iso(self.maturity)
        if self.kind == "tips":
            d["reference_cpi_on_dated_date"] = self.base_cpi
        return d

    def bond(self, settle: date) -> Bond:
        return Bond(self.coupon, self.maturity, settle, self.dc)


ISSUERS = ("Northwind Energy Corp", "Bluegate Utilities Inc", "Harbor Rail Holdings", "Cobalt Foods Co",
           "Larchmont Telecom Inc", "Pinecrest Health Systems", "Granite Logistics Corp", "Ashby Chemical Co")


def treasury(rng: random.Random, settle: date, lo_years: float, hi_years: float) -> Sec:
    """A Treasury note or bond maturing on the 15th, issued at a standard tenor before `settle`."""
    years = rng.uniform(lo_years, hi_years)
    m = settle + timedelta(days=int(years * 365.25))
    maturity = date(m.year, m.month, 15)
    tenor = rng.choice([t for t in TENORS if t >= years + 0.3])
    issue = add_months(maturity, -12 * tenor)
    if issue >= settle - timedelta(10):
        raise Redraw("issued after settlement")
    return Sec("note" if tenor <= 10 else "bond", coupon_8ths(rng, 0.625, 5.0), maturity, issue)


def corporate(rng: random.Random, settle: date, lo_years: float, hi_years: float) -> Sec:
    years = rng.uniform(lo_years, hi_years)
    m = settle + timedelta(days=int(years * 365.25))
    maturity = date(m.year, m.month, rng.randint(1, 27))
    tenor = rng.choice([t for t in (5, 7, 10, 12, 15, 20, 30) if t >= years + 0.5])
    issue = add_months(maturity, -12 * tenor)
    if issue >= settle - timedelta(10):
        raise Redraw("issued after settlement")
    return Sec("corp", round(rng.uniform(3.5, 7.0) * 20) / 20, maturity, issue, "30/360-us",
               issuer=rng.choice(ISSUERS))


def cpi_path(rng: random.Random, first: date, last: date) -> dict:
    """CPI-U NSA by (year, month): ~2.5-4% a year with monthly noise, near realistic levels."""
    months = (first.year - 2020) * 12 + first.month - 1
    level = 258.0 * 1.0026 ** months * rng.uniform(0.985, 1.015)
    cpi, mo = {}, date(first.year, first.month, 1)
    while mo <= last:
        cpi[(mo.year, mo.month)] = round(level, 3)
        level *= 1 + rng.gauss(0.0025, 0.0022)
        mo = add_months(mo, 1)
    return cpi


def tips(rng: random.Random, settle: date, lo_years: float, hi_years: float, until: date | None = None):
    """A 5- or 10-year TIPS maturing on the 15th of Jan/Apr/Jul/Oct, its CPI path and base CPI."""
    years = rng.uniform(lo_years, hi_years)
    m = settle + timedelta(days=int(years * 365.25))
    month = min((1, 4, 7, 10), key=lambda x: abs(x - m.month))
    maturity = date(m.year, month, 15)
    tenor = rng.choice([t for t in (5, 10, 30) if t >= years + 0.3])
    dated = add_months(maturity, -12 * tenor)
    if not date(2020, 6, 1) <= dated <= settle - timedelta(20):
        raise Redraw("TIPS dated date out of range")
    end = until or settle
    cpi = cpi_path(rng, add_months(date(dated.year, dated.month, 1), -4), add_months(date(end.year, end.month, 1), -1))
    base = round_half_up(Fraction(ref_cpi(dated, cpi)), 5)
    return Sec("tips", coupon_8ths(rng, 0.125, 2.375), maturity, dated, base_cpi=base), cpi


def cpi_months(d: date) -> list[tuple[int, int]]:
    """The two CPI-U months a reference CPI for `d` uses: m-3 and m-2."""
    a, b = add_months(date(d.year, d.month, 1), -3), add_months(date(d.year, d.month, 1), -2)
    return [(a.year, a.month), (b.year, b.month)]


def index_ratio(d: date, cpi: dict, base: float, lag: int = 3, rounded=True, interp=True) -> float:
    if interp:
        rc = ref_cpi(d, cpi, lag=lag)
    else:
        m = add_months(date(d.year, d.month, 1), -lag)
        rc = cpi[(m.year, m.month)]
    if not rounded:
        return rc / base
    return round_half_up(Fraction(str(round_half_up(Fraction(rc), 5))) / Fraction(str(base)), 5)


def ql_index_ratio(d: date, cpi: dict, base: float) -> float:
    """Check: QuantLib's 3-month-lag, linearly interpolated USCPI fixing, exact-fraction rounding."""
    ql.Settings.instance().evaluationDate = qd(d)
    idx = ql.USCPI()
    idx.clearFixings()
    for (y, mm), v in cpi.items():
        idx.addFixing(ql.Date(1, mm, y), v)
    rc = round_half_up(Fraction(ql.CPI.laggedFixing(idx, qd(d), ql.Period(3, ql.Months), ql.CPI.Linear)), 5)
    idx.clearFixings()
    return float(round_half_up(Fraction(str(rc)) / Fraction(str(base)), 5))


def bill(rng: random.Random, settle: date) -> Sec:
    weeks = rng.choice([13, 26])
    issue = settle - timedelta(days=rng.randrange(7, 7 * weeks - 21))
    issue -= timedelta((issue.weekday() - 3) % 7)  # bills issue on Thursdays
    maturity = issue + timedelta(weeks=weeks)
    if maturity in SIFMA or issue in SIFMA or (maturity - settle).days < 14:
        raise Redraw("bill dates")
    return Sec("bill", 0.0, maturity, issue, weeks=weeks)


def settle_day(rng: random.Random, lo: date, hi: date) -> date:
    d = rand_date(rng, lo, hi)
    hs = set(bond_holidays(d - timedelta(7), d + timedelta(7)))
    if d.weekday() >= 5 or d in hs or ambiguous_days(d - timedelta(3), d + timedelta(3)):
        raise Redraw("not a clear business day")
    return d


def on_grid(x: float, n: int = 128) -> float:
    return math.floor(x * n + 0.5) / n


# ------------------------------------------------------------------ valuation-service requests

RISK = ["MARKET_VALUE", "DV01", "MODIFIED_DURATION", "DIRTY_PRICE", "YIELD_TO_MATURITY", "ACCRUED_INTEREST"]


def vs_req(sec: Sec, settle: date, clean: float, face: float, measures: list[str], cpi: dict | None = None) -> dict:
    req = {"product_type": sec.product, "issue_date": iso(sec.issue), "maturity_date": iso(sec.maturity),
           "settlement": iso(settle), "clean_price": round(clean, 10), "face": face, "measures": measures}
    if sec.kind != "bill":
        req.update(coupon=sec.coupon, frequency=2, day_count=VS_DC[sec.dc])
    if sec.kind == "tips":
        req.update(base_cpi=sec.base_cpi, cpi=[[y, m, cpi[(y, m)]] for y, m in cpi_months(settle)])
    return req


def vs_measures(sec: Sec, settle: date, clean: float, face: float, measures=RISK, cpi=None) -> dict:
    return vs_value(vs_req(sec, settle, clean, face, list(measures), cpi))["measures"]


def vs_at_yield(sec: Sec, settle: date, y: float, face: float, measures=RISK) -> dict:
    """Service measures at our street-convention price for yield `y`; its yield must round-trip."""
    b = sec.bond(settle)
    clean = b.dirty(y) - b.accrued
    m = vs_measures(sec, settle, clean, face, measures)
    if abs(fk.measure({"measures": m}, "YIELD_TO_MATURITY") - y) > 1e-8:
        raise Redraw("valuation-service yield round trip")
    return m


def vs_lots(req: dict) -> dict:
    """ADJUSTED_COST_BASIS / TAX_PROFIT_LOSS for a bond with tax lots. ``fintekkers.value`` has no
    lot inputs, so this builds the same request and adds BondInput.cost_basis (CostBasisInput:
    default elections, i.e. §171 premium amortisation elected) and the original issue price (par),
    which the service requires for OID. Replies are recorded and replayed like ``fintekkers.value``.
    req: a ``fintekkers.value`` request plus "lots": [[open (trade) date, face, clean price]]."""
    key = fk.request_key(req)
    m = fk.mode()
    if m == "replay":
        try:
            return fk._fixtures()[key]
        except KeyError:
            raise fk.NotRecorded(f"no recorded valuation-service reply for {key}: {req}") from None
    if m not in ("live", "record"):
        raise ValueError(f"VB_FINTEKKERS must be live, record or replay, not {m!r}")
    from fintekkers.models.position.measure_pb2 import MeasureProto as M
    from fintekkers.models.position.tax_lot_pb2 import TaxLotProto
    from fintekkers.models.security.bond.issuance_pb2 import IssuanceProto
    from fintekkers.requests.valuation.product_inputs_pb2 import CostBasisInput
    from fintekkers.wrappers.models.util.serialization import ProtoSerializationUtil as S

    request = fk._build(req)
    bond_input = request.product_input.bond
    bond_input.security.bond_details.issuance_info.append(
        IssuanceProto(price_for_single_price_auction=S.serialize(Decimal(100))))
    bond_input.cost_basis.CopyFrom(CostBasisInput(lots=[
        TaxLotProto(open_date=S.serialize(date.fromisoformat(d)), open_quantity=S.serialize(Decimal(str(q))),
                    price=S.serialize(Decimal(str(p)))) for d, q, p in req["lots"]]))
    resp = fk._get_stub().RunValuation(request, timeout=30)
    reply = {"measures": {M.Name(e.measure): float(S.deserialize(e.measure_decimal_value))
                          for e in resp.measure_results},
             "warnings": [w.detail.message_for_user for w in resp.summary.warnings]}
    if m == "record":
        fk._save(key, reply)
    return reply


# ------------------------------------------------------------------ independent checks

def ql_position(sec: Sec, settle: date, clean: float, face: float, ratio: float = 1.0) -> dict:
    """QuantLib: market value (dirty, x index ratio), DV01 ($/bp, central bump) and modified duration."""
    qb = ql_bond(sec.coupon, sec.maturity, settle, sec.dc)
    y = ql_yield(qb, clean, settle, sec.dc)
    r = ql_risk(qb, y, settle, sec.dc)
    return {"mv": (clean + qb.accruedAmount(qd(settle))) * ratio * face / 100,
            "dv01": r["dv01"] * face / 1e6 * ratio, "mod": r["modified"], "yield": y}


def bill_check(sec: Sec, settle: date, d_pct: float, face: float) -> dict:
    """Exact fractions: price 100(1-dt/360) and the modified duration (t/365)(P/100) the service
    reports for a bill (= (t/365)/(1+it/365) with i = (100/P-1)365/t, the simple rate). No yield is
    returned: the service's YIELD_TO_MATURITY for a bill is annually compounded, (100/P)^(365/t)-1,
    and its bill investment rate is BOND_EQUIVALENT_YIELD (simple up to a half-year, quadratic above)."""
    t = (sec.maturity - settle).days
    p = 100 * (1 - Fraction(str(d_pct)) / 100 * t / 360)
    mod = Fraction(t, 365) * p / 100
    return {"price": float(p), "mv": float(p * Fraction(face) / 100), "mod": float(mod),
            "dv01": float(mod * p * Fraction(face) / 100 / 10000)}


# ================================================================== A. portfolio risk (L4)

def quote_text(price: float, rng: random.Random, in_32nds: bool) -> str:
    return to_32nds(price, rng) if in_32nds else f"{price:.6f}".rstrip("0").rstrip(".")


def face_text(face: int, parens: bool) -> str:
    if face < 0:
        return f"({-face:,})" if parens else f"-{-face:,}"
    return f"{face:,}"


def build_portfolio(rng: random.Random, iid: str) -> Instance:
    settle = settle_day(rng, FIRST_SETTLE, LAST_SETTLE - timedelta(10))
    secs: list[Sec] = [treasury(rng, settle, 1.5, 10.0)]
    if rng.random() < 0.6:
        secs.append(treasury(rng, settle, 10.0, 28.0))
    tsec, cpi = tips(rng, settle, 2.0, 9.5)
    secs.append(tsec)
    secs.append(corporate(rng, settle, 2.0, 12.0))
    if len(secs) < 5 and rng.random() < 0.4:
        secs.append(corporate(rng, settle, 2.0, 12.0))
    secs.append(bill(rng, settle))
    order = list(range(len(secs)))
    rng.shuffle(order)
    secs = [secs[i] for i in order]
    if len({s.ticker for s in secs}) < len(secs):
        raise Redraw("duplicate security")
    in_32nds = rng.random() < 0.7
    parens = rng.random() < 0.5
    tsy_curve = rng.uniform(3.2, 4.4)
    lines = []
    for s in secs:
        face = rng.choice([1, 2, 3, 5, 7, 10, 15, 20, 25]) * 1_000_000
        if s.kind == "bill":
            face = rng.choice([5, 10, 15, 20, 25, 30]) * 1_000_000
            d_pct = round(round(rng.uniform(3.0, 4.6) / 0.005) * 0.005, 3)
            t = (s.maturity - settle).days
            lines.append({"sec": s, "face": face, "clean": 100 * (1 - d_pct / 100 * t / 360), "disc": d_pct,
                          "quote": f"{d_pct:.3f}% disc"})
            continue
        b = s.bond(settle)
        if b.settle == b.prev or b.n < 3:
            raise Redraw("settles on a coupon date")
        yrs = (s.maturity - settle).days / 365.25
        if s.kind == "tips":
            y = rng.uniform(0.6, 2.4) / 100
        elif s.kind == "corp":
            y = (tsy_curve + 0.03 * yrs + rng.uniform(0.6, 2.4)) / 100
        else:
            y = (tsy_curve + 0.04 * yrs + rng.uniform(-0.15, 0.15)) / 100
        clean = b.dirty(y) - b.accrued
        if s.kind == "corp":
            clean = round(clean, 3)
            quote = f"{clean:.3f}"
        else:
            clean = on_grid(clean)
            quote = quote_text(clean, rng, in_32nds)
        lines.append({"sec": s, "face": face, "clean": clean, "quote": quote})
    n_short = 1 if len(lines) < 5 or rng.random() < 0.6 else 2
    for ln in rng.sample(lines, n_short):
        ln["face"] = -ln["face"]
    ir = index_ratio(settle, cpi, tsec.base_cpi)

    ans_mv, ans_dv01, ans_md = [], [], []
    chk = []
    for ln in lines:
        s = ln["sec"]
        m = vs_measures(s, settle, ln["clean"], ln["face"], cpi=cpi if s.kind == "tips" else None)
        ln["vs"] = m
        ans_mv.append(fk.measure({"measures": m}, "MARKET_VALUE"))
        ans_dv01.append(fk.measure({"measures": m}, "DV01"))
        ans_md.append(fk.measure({"measures": m}, "MODIFIED_DURATION"))
        if s.kind == "bill":
            chk.append(bill_check(s, settle, ln["disc"], ln["face"]))
        elif s.kind == "tips":
            chk.append(ql_position(s, settle, ln["clean"], ln["face"], ql_index_ratio(settle, cpi, s.base_cpi)))
        else:
            chk.append(ql_position(s, settle, ln["clean"], ln["face"]))
    gross = sum(abs(v) for v in ans_mv)
    total = sum(ans_mv)
    if total < 0.3 * gross:
        raise Redraw("net market value too small against the shorts")
    dv01 = sum(ans_dv01)
    if dv01 < 0.3 * sum(abs(v) for v in ans_dv01):
        raise Redraw("net DV01 too small against the shorts")
    answers = {"total_market_value": total, "portfolio_dv01": dv01,
               "mv_weighted_modified_duration": sum(v * d for v, d in zip(ans_mv, ans_md)) / total}
    c_mv = sum(c["mv"] for c in chk)
    c_dv01 = sum(c["dv01"] for c in chk)
    # check: duration as DV01 x 10,000 / market value (algebraically the same weighting)
    check = {"total_market_value": c_mv, "portfolio_dv01": c_dv01,
             "mv_weighted_modified_duration": c_dv01 * 1e4 / c_mv}

    # ---- variants: recompute per line under a wrong convention
    def per_line(ln, i, **kw):
        s, face, clean = ln["sec"], ln["face"], ln["clean"]
        if kw.get("unsigned"):
            face = abs(face)
        if s.kind == "bill":
            c = bill_check(s, settle, ln["disc"], face)
            mv, md = c["mv"], c["mod"]
            if kw.get("drop_bill"):
                return mv, 0.0, 0.0, face
            return mv, md * mv / 1e4, md, face
        b = s.bond(settle)
        if kw.get("dash_decimal") and s.kind in ("note", "bond", "tips") and "-" in ln["quote"]:
            q = ln["quote"]
            clean = float(q.split("-")[0]) + int(q.split("-")[1][:2]) / 100
        dc = kw.get("dc", {}).get(s.kind, s.dc)
        if dc != s.dc:
            b = Bond(s.coupon, s.maturity, settle, dc)
        y = b.yield_from_clean(clean)
        md = b.risk(y)["modified"]
        r = ir if s.kind == "tips" and not kw.get("no_ratio") else 1.0
        dirty = clean if kw.get("clean_only") else clean + b.accrued
        mv = dirty * r * face / 100
        return mv, md * mv / 1e4, md, face

    def alt(**kw):
        rows = [per_line(ln, i, **kw) for i, ln in enumerate(lines)]
        mv = sum(r[0] for r in rows)
        out = {"total_market_value": mv, "portfolio_dv01": sum(r[1] for r in rows),
               "mv_weighted_modified_duration": sum(r[0] * r[2] for r in rows) / mv}
        if kw.get("face_weighted"):
            out = {"mv_weighted_modified_duration": sum(r[3] * r[2] for r in rows) / sum(r[3] for r in rows)}
        return out
    variants = {
        "clean-not-dirty": alt(clean_only=True),
        "tips-not-index-ratio-adjusted": alt(no_ratio=True),
        "short-sign-ignored": alt(unsigned=True),
        "bill-dv01-omitted": {k: v for k, v in alt(drop_bill=True).items() if k != "total_market_value"},
        "duration-weighted-by-face": alt(face_weighted=True),
        "corporate-act-act": alt(dc={"corp": "act/act-icma"}),
    }
    if any("-" in ln["quote"] for ln in lines if ln["sec"].kind != "corp"):
        variants["32nds-read-as-decimal"] = alt(dash_decimal=True)

    blotter = [f"BOOK RATES-RV-2   POSITIONS FOR SETTLEMENT {settle.strftime('%d-%b-%Y').upper()}",
               f"{'#':<3}{'SECURITY':<24}{'FACE (USD)':>16}   PRICE"]
    for k, ln in enumerate(lines, 1):
        blotter.append(f"{k:<3}{ln['sec'].ticker:<24}{face_text(ln['face'], parens):>16}   {ln['quote']}")
    table = {f"{y:04d}-{mm:02d}": v for (y, mm), v in sorted(cpi.items())
             if date(y, mm, 1) >= add_months(date(settle.year, settle.month, 1), -6)}
    outputs = [
        Output("total_market_value", "USD", ab(1.0),
               "total market value of the book including accrued interest, shorts negative"),
        Output("portfolio_dv01", "USD per bp", rel(1e-3),
               "dollars the book gains if every position's yield falls 1bp (the TIPS's real yield), shorts "
               "counting negative"),
        Output("mv_weighted_modified_duration", "years", ab(0.005),
               "average of the positions' modified durations weighted by their signed market values"),
    ]
    return Instance(
        iid, AREA, 4, "bonds.portfolio-risk-chained",
        instrument={"security_master": [ln["sec"].master() for ln in lines]},
        market={"position_blotter": "\n".join(blotter), "cpi_u_nsa": table,
                "notes": "Treasury and TIPS prices are dealer quotes; the bill is quoted at its discount rate; "
                         "the corporate price is in decimal; faces in parentheses or with a minus sign are short"},
        question=("Value this book for settlement on the blotter date. Give its total market value including "
                  "accrued interest, with short positions negative (total_market_value); its DV01, the dollar "
                  "gain on the whole book if every position's yield (the real yield for the TIPS) falls by one "
                  "basis point, shorts counting negative (portfolio_dv01); and the market-value-weighted modified "
                  "duration of the book, weighting each position's modified duration by its signed market value "
                  "(mv_weighted_modified_duration)."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[(f"answers: {VS} MARKET_VALUE, DV01 and MODIFIED_DURATION per position (signed face; TIPS "
                  "with its CPI-U readings, bill at its discount price), summed and MV-weighted"),
                 ("check: QuantLib FixedRateBond yield, central-bump DV01 and accrued per position (TIPS x the "
                  "QuantLib USCPI lagged-interpolated index ratio); bill in exact fractions; duration as "
                  "sum DV01 x 10,000 / sum MV")],
    )


# ================================================================== B. Treasury hedge of a corporate (L3)

def build_hedge(rng: random.Random, iid: str) -> Instance:
    settle = settle_day(rng, FIRST_SETTLE, LAST_SETTLE - timedelta(10))
    corp = corporate(rng, settle, 4.0, 12.0)
    tsy = treasury(rng, settle, 2.0, 30.0)
    yrs_c = (corp.maturity - settle).days / 365.25
    yrs_t = (tsy.maturity - settle).days / 365.25
    if not 0.4 * yrs_c <= yrs_t <= 2.6 * yrs_c or abs(yrs_t - yrs_c) < 1.0:
        raise Redraw("hedge maturity too far from (or too close to) the corporate's")
    bc, bt = corp.bond(settle), tsy.bond(settle)
    if min(bc.n, bt.n) < 4 or bc.settle == bc.prev or bt.settle == bt.prev:
        raise Redraw("degenerate schedule")
    face = rng.choice([5, 10, 15, 20, 25, 40, 50]) * 1_000_000
    yt0 = (rng.uniform(3.2, 4.4) + 0.04 * yrs_t) / 100
    t_clean = on_grid(bt.dirty(yt0) - bt.accrued)
    corp_by_yield = rng.random() < 0.5
    if corp_by_yield:
        yc_pct = round(yt0 * 100 + rng.uniform(0.7, 2.5), 3)
        yc = yc_pct / 100
        c_clean = bc.dirty(yc) - bc.accrued
    else:
        c_clean = round(bc.dirty(yt0 + rng.uniform(0.007, 0.025)) - bc.accrued, 3)
    n_bp = rng.choice([50, 75, 100, 150, 200])
    m_bp = rng.choice([10, 15, 20, 25, 40, 50])

    mc = vs_measures(corp, settle, c_clean, face)
    mt = vs_measures(tsy, settle, t_clean, 1_000_000)
    yc = fk.measure({"measures": mc}, "YIELD_TO_MATURITY")
    yt = fk.measure({"measures": mt}, "YIELD_TO_MATURITY")
    if corp_by_yield and abs(yc - yc_pct / 100) > 1e-8:
        raise Redraw("valuation-service yield round trip")
    dv01_c, dv01_t = mc["DV01"], mt["DV01"] / 1_000_000  # position $ / bp; Treasury per 1 face
    hedge = dv01_c / dv01_t
    dp_c0, dp_t0 = mc["DIRTY_PRICE"], mt["DIRTY_PRICE"]
    up_c = vs_at_yield(corp, settle, yc + n_bp / 1e4, face)
    up_t = vs_at_yield(tsy, settle, yt + n_bp / 1e4, 1_000_000)
    wide = vs_at_yield(corp, settle, yc + m_bp / 1e4, face)
    leg_c = (up_c["DIRTY_PRICE"] - dp_c0) * face / 100
    leg_t = (up_t["DIRTY_PRICE"] - dp_t0) * hedge / 100
    answers = {"treasury_face_to_sell": hedge, "pnl_parallel_shift": leg_c - leg_t,
               "pnl_spread_widening": (wide["DIRTY_PRICE"] - dp_c0) * face / 100, "cs01": -dv01_c}

    # check: QuantLib yields, central-bump DV01s and clean prices at the shifted yields
    qc, qt = ql_bond(corp.coupon, corp.maturity, settle, corp.dc), ql_bond(tsy.coupon, tsy.maturity, settle, tsy.dc)
    qyc, qyt = ql_yield(qc, c_clean, settle, corp.dc), ql_yield(qt, t_clean, settle, tsy.dc)
    rc, rt = ql_risk(qc, qyc, settle, corp.dc), ql_risk(qt, qyt, settle, tsy.dc)
    q_hedge = rc["dv01"] * face / 1e6 / (rt["dv01"] / 1e6)

    def qdirty(qb, y, dc):
        return ql_risk(qb, y, settle, dc)["dirty"]
    q_leg_c = (qdirty(qc, qyc + n_bp / 1e4, corp.dc) - rc["dirty"]) * face / 100
    q_leg_t = (qdirty(qt, qyt + n_bp / 1e4, tsy.dc) - rt["dirty"]) * q_hedge / 100
    check = {"treasury_face_to_sell": q_hedge, "pnl_parallel_shift": q_leg_c - q_leg_t,
             "pnl_spread_widening": (qdirty(qc, qyc + m_bp / 1e4, corp.dc) - rc["dirty"]) * face / 100,
             "cs01": -rc["dv01"] * face / 1e6}

    def with_hedge(h):
        return {"treasury_face_to_sell": h, "pnl_parallel_shift": leg_c - (up_t["DIRTY_PRICE"] - dp_t0) * h / 100}
    variants = {
        "hedge-by-face": with_hedge(face),
        "hedge-by-modified-duration": with_hedge(face * mc["MODIFIED_DURATION"] / mt["MODIFIED_DURATION"]),
        "dv01-linear-approximation": {"pnl_parallel_shift": 0.0, "pnl_spread_widening": -dv01_c * m_bp},
        "hedge-neutralises-credit": {"pnl_spread_widening": 0.0, "cs01": 0.0},
        "sign-flipped": {"pnl_parallel_shift": -answers["pnl_parallel_shift"],
                         "pnl_spread_widening": -answers["pnl_spread_widening"], "cs01": dv01_c},
    }
    # daycount slip on the corporate: act/act instead of 30/360
    ba = Bond(corp.coupon, corp.maturity, settle, "act/act-icma")
    ya = ba.yield_from_clean(c_clean) if not corp_by_yield else yc
    ca = c_clean if not corp_by_yield else ba.dirty(ya) - ba.accrued
    dva = ba.risk(ya)["modified"] * (ca + ba.accrued) / 100 * face / 1e4
    ha = dva / dv01_t
    variants["corporate-act-act"] = {
        "treasury_face_to_sell": ha,
        "pnl_parallel_shift": (ba.dirty(ya + n_bp / 1e4) - ba.dirty(ya)) * face / 100
        - (up_t["DIRTY_PRICE"] - dp_t0) * ha / 100,
        "pnl_spread_widening": (ba.dirty(ya + m_bp / 1e4) - ba.dirty(ya)) * face / 100, "cs01": -dva}

    # the parallel-shift P&L is sensitive to the hedge face: allow the hedge face's tolerance through it
    tol_h = 2e-4
    tol_pnl = max(5.0, round(abs(leg_t) * tol_h * 1.5))
    outputs = [
        Output("treasury_face_to_sell", "USD face", rel(tol_h),
               "face amount of the Treasury to sell so the hedged position has zero DV01 (unrounded)"),
        Output("pnl_parallel_shift", "USD", ab(tol_pnl),
               f"P&L of the hedged position, by full revaluation, if Treasury yields rise {n_bp}bp and the "
               "spread is unchanged"),
        Output("pnl_spread_widening", "USD", ab(5.0),
               f"P&L of the hedged position, by full revaluation, if the spread widens {m_bp}bp and Treasury "
               "yields are unchanged"),
        Output("cs01", "USD per bp", rel(1e-3),
               "change in the hedged position's value for a 1bp widening of the spread (signed)"),
    ]
    corp_mkt = ({"corporate_yield_to_maturity_pct": yc_pct} if corp_by_yield
                else {"corporate_clean_price": c_clean})
    return Instance(
        iid, AREA, 3, "bonds.treasury-hedge-chained",
        instrument={"position": {**corp.master(), "face_amount_usd": face, "side": "long"},
                    "hedge_instrument": tsy.master()},
        market={"settlement_date": iso(settle), **corp_mkt, "treasury_price_32nds": to_32nds(t_clean, rng),
                "spread_definition": "the corporate bond's yield to maturity minus the Treasury's yield to "
                                     "maturity, each quoted the way its market quotes it"},
        question=(f"You hold the corporate bond and hedge its interest-rate risk by selling the Treasury, for "
                  f"settlement on the settlement date. (1) What face of the Treasury must you sell so the hedged "
                  f"position's DV01 is zero (treasury_face_to_sell)? (2) If Treasury yields then rise {n_bp}bp in "
                  f"parallel with the spread unchanged, what is the hedged position's P&L, revaluing both bonds in "
                  f"full at the new yields for the same settlement date (pnl_parallel_shift)? (3) If instead the "
                  f"spread widens {m_bp}bp with Treasury yields unchanged, what is the hedged position's P&L "
                  f"(pnl_spread_widening)? (4) What is the hedged position's credit spread exposure, its change in "
                  f"value for a 1bp widening of the spread (cs01)?"),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[(f"answers: {VS} DV01, YIELD_TO_MATURITY, MODIFIED_DURATION and DIRTY_PRICE for both bonds; "
                  "shifted dirty prices from the service at our street-convention prices for the shifted "
                  "yields (its YIELD_TO_MATURITY must give each shifted yield back)"),
                 ("check: QuantLib BondFunctions.bondYield, central-bump DV01 and cleanPrice + accruedAmount "
                  "at the shifted yields (Thirty360 USA corporate, ActualActual ISMA Treasury)")],
    )


# ================================================================== C. lots, premium amortisation, tax P&L (L4)

def yield_to_cost(c: float, maturity: date, start: date, price: float, f: int = 2) -> tuple[float, list[date]]:
    """Check: the lot's periodic yield to cost by bisection. A short first period from the lot's
    settlement accrues at simple interest and the seller's accrued interest is netted from the
    first coupon (Treas. Reg. §1.61-7(d)); then whole coupon periods."""
    cds = coupon_dates(maturity, f, start)
    prev, flows = cds[0], cds[1:]
    cpn, per = c / f, (flows[0] - prev).days
    w = (flows[0] - start).days / per
    bought_accrued = cpn * (start - prev).days / per

    def pv(y):
        df = 1 / (1 + y * w)
        s = (cpn - bought_accrued) * df
        for _ in flows[1:]:
            df /= 1 + y
            s += cpn * df
        return s + 100 * df
    lo, hi = -0.2, 0.2
    for _ in range(200):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if pv(mid) > price else (lo, mid)
    return (lo + hi) / 2, flows


def basis_closed_form(c: float, maturity: date, start: date, price: float, asof: date, f: int = 2) -> float:
    """Check: on each coupon date the constant-yield basis is the price of the remaining flows at the
    yield to cost (annuity closed form); between dates it moves ratably by day."""
    y, flows = yield_to_cost(c, maturity, start, price, f)
    n = len(flows)

    def on_coupon(k):  # basis right after the coupon on flows[k]
        r = n - 1 - k
        return c / f * (1 - (1 + y) ** -r) / y + 100 * (1 + y) ** -r if r else 100.0
    ends, bases = [start] + flows, [price] + [on_coupon(k) for k in range(n)]
    for i in range(n):
        if asof < ends[i + 1]:
            return bases[i] + (bases[i + 1] - bases[i]) * (asof - ends[i]).days / (ends[i + 1] - ends[i]).days
    return 100.0


def basis_variant(c: float, maturity: date, start: date, price: float, asof: date, how: str) -> float:
    """Wrong-method bases: straight-line to par, or compounded (not ratable) within the period."""
    if how == "straight-line":
        return price + (100 - price) * (asof - start).days / (maturity - start).days
    y, flows = yield_to_cost(c, maturity, start, price)
    cds = coupon_dates(maturity, 2, start)
    per0 = (flows[0] - cds[0]).days
    w = (flows[0] - start).days / per0
    bought = c / 2 * (start - cds[0]).days / per0
    b, frm = price, start
    for k, d in enumerate(flows):
        frac_end = w if k == 0 else 1.0
        cpn = c / 2 - (bought if k == 0 else 0.0)
        if asof < d:
            f = (asof - frm).days / (d - frm).days * frac_end
            return b * (1 + y) ** f - cpn * f / frac_end
        b = b * (1 + y * w) - cpn if k == 0 else b * (1 + y) - cpn
        frm = d
    return 100.0


def build_lots(rng: random.Random, iid: str) -> Instance:
    t1 = rand_date(rng, date(2025, 1, 6), date(2027, 3, 31))
    t2 = t1 + timedelta(days=rng.randint(45, 300))
    t3 = t2 + timedelta(days=rng.randint(40, 330))
    hol = set(bond_holidays(t1 - timedelta(10), t3 + timedelta(10)))
    if t3 > LAST_SETTLE - timedelta(5):
        raise Redraw("past the calendar")
    for t in (t1, t2, t3):
        if t.weekday() >= 5 or t in hol or ambiguous_days(t - timedelta(2), t + timedelta(5)):
            raise Redraw("trade date not a clear business day")
    s1, s2, s3 = (add_business_days(t, 1, hol) for t in (t1, t2, t3))
    # a high-coupon note from the 2023-2024 auctions, bought later at a premium
    tenor = rng.choice([5, 7, 10])
    issue = add_months(date(2023, 1, 15), rng.randrange(24))
    maturity = add_months(issue, 12 * tenor)
    if issue >= s1 - timedelta(15) or (maturity - s3).days < 2 * 365:
        raise Redraw("issued after the first purchase, or matures too soon after the sale")
    sec = Sec("note", coupon_8ths(rng, 4.25, 5.0), maturity, issue)
    cds = coupon_dates(maturity, 2, s1)
    paid = [d for d in cds if s1 < d <= s3]
    if not any(s2 < d <= s3 for d in paid) or any(d in (s1, s2, s3) for d in cds):
        raise Redraw("no coupon between the second purchase and the sale, or a trade settles on a coupon date")
    base_y = sec.coupon - rng.uniform(0.5, 1.6)
    prices = []
    for s in (s1, s2, s3):
        y = max(1.0, base_y + rng.uniform(-0.5, 0.5)) / 100
        b = sec.bond(s)
        prices.append(math.floor((b.dirty(y) - b.accrued) * 64 + 0.5) / 64)
    p1, p2, p3 = prices
    if min(p1, p2) <= 100.5:
        raise Redraw("lots must be bought at a premium")
    f1 = rng.choice([1, 2, 3, 4, 5]) * 1_000_000
    f2 = rng.choice([1, 2, 3, 4, 5]) * 1_000_000
    sold = f1 + rng.randint(1, f2 // 250_000 - 1) * 250_000 if f2 > 250_000 else 0
    if not f1 < sold < f1 + f2:
        raise Redraw("sale must cut into the second lot")
    relieve = [(t1, f1, p1), (t2, sold - f1, p2)]

    def req(face, lots, measures):
        return {"product_type": sec.product, "coupon": sec.coupon, "frequency": 2, "day_count": "ACT_ACT_ICMA",
                "issue_date": iso(sec.issue), "maturity_date": iso(maturity), "settlement": iso(s3),
                "clean_price": p3, "face": face,
                "lots": [[iso(t), q, p] for t, q, p in lots], "measures": measures}
    acb1 = vs_lots(req(f1, [(t1, f1, p1)], ["ADJUSTED_COST_BASIS"]))
    acb2 = vs_lots(req(f2, [(t2, f2, p2)], ["ADJUSTED_COST_BASIS"]))
    tax = vs_lots(req(sold, relieve, ["TAX_PROFIT_LOSS", "ADJUSTED_COST_BASIS"]))
    a1, a2 = fk.measure(acb1, "ADJUSTED_COST_BASIS"), fk.measure(acb2, "ADJUSTED_COST_BASIS")
    answers = {"lot1_adjusted_basis": a1, "lot2_adjusted_basis": a2,
               "realized_gain": fk.measure(tax, "TAX_PROFIT_LOSS")}

    # check: our closed-form basis, settlement dates from numpy's business-day calendar
    hl = sorted(hol)
    q1, q2, q3 = (np_busday(t, 1, hl) for t in (t1, t2, t3))
    c1 = basis_closed_form(sec.coupon, maturity, q1, p1, q3)
    c2 = basis_closed_form(sec.coupon, maturity, q2, p2, q3)
    F = Fraction
    gain = (F(str(p3)) * sold / 100) - F(c1) * f1 / 100 - F(c2) * (sold - f1) / 100
    check = {"lot1_adjusted_basis": c1, "lot2_adjusted_basis": c2, "realized_gain": float(gain)}

    def gain_of(b1, b2, lifo=False, proceeds=p3):
        if lifo:
            rest = sold - f2
            return proceeds * sold / 100 - b2 * f2 / 100 - b1 * rest / 100
        return proceeds * sold / 100 - b1 * f1 / 100 - b2 * (sold - f1) / 100
    st1, st2 = (basis_variant(sec.coupon, maturity, s, p, s3, "straight-line") for s, p in ((s1, p1), (s2, p2)))
    cp1, cp2 = (basis_variant(sec.coupon, maturity, s, p, s3, "compounded") for s, p in ((s1, p1), (s2, p2)))
    ai3 = sec.bond(s3).accrued
    t0_1 = basis_closed_form(sec.coupon, maturity, t1, p1, t3)
    t0_2 = basis_closed_form(sec.coupon, maturity, t2, p2, t3)
    variants = {
        "straight-line-amortisation": {"lot1_adjusted_basis": st1, "lot2_adjusted_basis": st2,
                                       "realized_gain": gain_of(st1, st2)},
        "no-amortisation": {"lot1_adjusted_basis": p1, "lot2_adjusted_basis": p2, "realized_gain": gain_of(p1, p2)},
        "compounded-within-period": {"lot1_adjusted_basis": cp1, "lot2_adjusted_basis": cp2,
                                     "realized_gain": gain_of(cp1, cp2)},
        "settle-T+0": {"lot1_adjusted_basis": t0_1, "lot2_adjusted_basis": t0_2, "realized_gain": gain_of(t0_1, t0_2)},
        "dirty-proceeds": {"realized_gain": gain_of(a1, a2, proceeds=p3 + ai3)},
    }
    if sold > f2:
        variants["lifo-not-fifo"] = {"realized_gain": gain_of(a1, a2, lifo=True)}
    else:
        variants["lifo-not-fifo"] = {"realized_gain": p3 * sold / 100 - a2 * sold / 100}

    tol_b = 0.001
    outputs = [
        Output("lot1_adjusted_basis", "per 100 face", ab(tol_b),
               "adjusted tax basis of the first lot per 100 face at the sale's settlement date"),
        Output("lot2_adjusted_basis", "per 100 face", ab(tol_b),
               "adjusted tax basis of the second lot per 100 face at the sale's settlement date"),
        Output("realized_gain", "USD", ab(max(1.0, round(tol_b * sold / 100, 2))),
               "realized taxable gain (negative for a loss) on the sale"),
    ]
    face_fmt = "{:,}".format
    rows = [f"{t1.isoformat()}  BUY   {face_fmt(f1):>11}  {sec.ticker}  @ {to_32nds(p1, rng)}"]
    events = [(t2, f"{t2.isoformat()}  BUY   {face_fmt(f2):>11}  {sec.ticker}  @ {to_32nds(p2, rng)}"),
              (t3, f"{t3.isoformat()}  SELL  {face_fmt(sold):>11}  {sec.ticker}  @ {to_32nds(p3, rng)}")]
    for d in paid:
        held = f1 + (f2 if d > s2 else 0)
        events.append((d, (f"{d.isoformat()}  CPN   {face_fmt(held):>11}  {sec.ticker}  "
                          f"received {held * sec.coupon / 200:,.2f}")))
    rows += [r for _, r in sorted(events, key=lambda e: e[0])]
    return Instance(
        iid, AREA, 4, "bonds.lot-tax-pnl-chained",
        instrument={**sec.master(), "issued_at": "par"},
        market={"account": "taxable US account (calendar-year individual); the election to amortize bond "
                           "premium is in effect; lots are relieved first-in, first-out",
                "short_first_accrual_period": "for a lot's first accrual period (its settlement date to the next "
                                              "coupon date) use simple interest at the lot's yield over that "
                                              "fraction of a coupon period; the accrued interest paid to the "
                                              "seller is netted against the first coupon received",
                "trade_blotter": "\n".join(["TRADE DATE  SIDE         FACE  SECURITY           PRICE"] + rows)},
        question=("All trades are for regular settlement. For US federal income tax, compute each purchase lot's "
                  "adjusted basis per 100 face at the settlement date of the sale (lot1_adjusted_basis for the "
                  "first purchase, lot2_adjusted_basis for the second) and the realized gain or loss on the sale "
                  "(realized_gain, negative for a loss)."),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[(f"answers: {VS} ADJUSTED_COST_BASIS for each lot alone (CostBasisInput lot = trade date, face, "
                  "clean price; default elections, §171 premium elected; constant yield to cost, ratable by day "
                  "within an accrual period) and TAX_PROFIT_LOSS on the FIFO-relieved lots at the sale's clean "
                  "price, all at the sale's T+1 settlement date"),
                 ("check: own bisection yield to cost (simple-interest first period, seller's accrued netted from "
                  "the first coupon), basis on each coupon date in annuity closed form, ratable by day between; "
                  "settlement dates from numpy.busday_offset on the SIFMA closes; gain in exact fractions")],
    )


# ================================================================== E. TIPS breakeven and inflation compensation (L3)

def build_breakeven(rng: random.Random, iid: str) -> Instance:
    d1 = settle_day(rng, FIRST_SETTLE, LAST_SETTLE - timedelta(260))
    d2 = settle_day(rng, d1 + timedelta(60), d1 + timedelta(250))
    tsec, cpi = tips(rng, d1, 3.0, 9.5, until=d2)
    m = tsec.maturity + timedelta(days=rng.randint(-150, 150))
    r0 = rng.uniform(0.5, 2.4) / 100
    n0 = r0 + rng.uniform(1.8, 2.9) / 100
    # a nominal note with a coupon near today's yields (issued in the last few years)
    nominal = Sec("note", coupon_8ths(rng, max(0.5, n0 * 100 - 1.0), n0 * 100 + 0.5), date(m.year, m.month, 15),
                  add_months(date(m.year, m.month, 15), -12 * (10 if (m - d1).days > 7 * 365 else 7)))
    if nominal.issue >= d1 - timedelta(10) or nominal.maturity == tsec.maturity:
        raise Redraw("nominal note issued after settlement")
    bt, bn = tsec.bond(d1), nominal.bond(d1)
    if bt.settle == bt.prev or bn.settle == bn.prev or min(bt.n, bn.n) < 4:
        raise Redraw("settles on a coupon date")
    t_clean = round(bt.dirty(r0) - bt.accrued, 3)
    n_clean = on_grid(bn.dirty(n0) - bn.accrued)
    face = rng.choice([1, 2, 5, 10, 20, 25]) * 1_000_000
    mt1 = vs_measures(tsec, d1, t_clean, face, ["REAL_YIELD", "INDEX_RATIO", "INFLATION_COMPENSATION"], cpi=cpi)
    mt2 = vs_measures(tsec, d2, t_clean, face, ["INDEX_RATIO", "INFLATION_COMPENSATION"], cpi=cpi)
    mn = vs_measures(nominal, d1, n_clean, 1_000_000, ["YIELD_TO_MATURITY"])
    real, nom = mt1["REAL_YIELD"] * 100, mn["YIELD_TO_MATURITY"] * 100
    ic = mt2["INFLATION_COMPENSATION"] - mt1["INFLATION_COMPENSATION"]
    if ic <= 0:
        raise Redraw("no inflation over the holding period")
    answers = {"real_yield": real, "nominal_yield": nom, "breakeven_bp": (nom - real) * 100,
               "inflation_compensation_earned": ic}
    q_real = ql_yield(ql_bond(tsec.coupon, tsec.maturity, d1, "act/act-icma"), t_clean, d1, "act/act-icma") * 100
    q_nom = ql_yield(ql_bond(nominal.coupon, nominal.maturity, d1, "act/act-icma"), n_clean, d1,
                     "act/act-icma") * 100
    qr1, qr2 = ql_index_ratio(d1, cpi, tsec.base_cpi), ql_index_ratio(d2, cpi, tsec.base_cpi)
    check = {"real_yield": q_real, "nominal_yield": q_nom, "breakeven_bp": (q_nom - q_real) * 100,
             "inflation_compensation_earned": float((Fraction(str(qr2)) - Fraction(str(qr1))) * face)}

    ir1 = index_ratio(d1, cpi, tsec.base_cpi)

    def ic_alt(**kw):
        return (index_ratio(d2, cpi, tsec.base_cpi, **kw) - index_ratio(d1, cpi, tsec.base_cpi, **kw)) * face
    r_adj = bt.yield_from_clean(t_clean * ir1) * 100
    real_ann = ((1 + real / 200) ** 2 - 1) * 100
    nom_ann = ((1 + nom / 200) ** 2 - 1) * 100
    variants = {
        "real-yield-from-adjusted-price": {"real_yield": r_adj, "breakeven_bp": (nom - r_adj) * 100},
        "nominal-annual-real-semiannual": {"nominal_yield": nom_ann, "breakeven_bp": (nom_ann - real) * 100},
        "real-annual-nominal-semiannual": {"real_yield": real_ann, "breakeven_bp": (nom - real_ann) * 100},
        "fisher-not-difference": {"breakeven_bp": ((1 + nom / 200) / (1 + real / 200) - 1) * 2e4},
        "no-interpolation": {"inflation_compensation_earned": ic_alt(interp=False)},
        "unrounded-index-ratio": {"inflation_compensation_earned": ic_alt(rounded=False)},
        "latest-cpi-no-lag": {"inflation_compensation_earned": ic_alt(lag=1, interp=False)},
        "lag-2-months": {"inflation_compensation_earned": ic_alt(lag=2)},
    }
    first = add_months(date(d1.year, d1.month, 1), -5)
    table = {f"{y:04d}-{mm:02d}": v for (y, mm), v in sorted(cpi.items()) if date(y, mm, 1) >= first}
    outputs = [
        Output("real_yield", "%", bp(0.1), "the TIPS's real yield to maturity at its quoted price"),
        Output("nominal_yield", "%", bp(0.1), "the nominal note's yield to maturity at its quoted price"),
        Output("breakeven_bp", "bp", ab(0.2), "breakeven inflation: nominal yield minus real yield, in bp"),
        Output("inflation_compensation_earned", "USD", ab(0.01),
               "increase in the TIPS holding's inflation compensation (inflation-adjusted principal minus face) "
               "from the purchase settlement date to the end date"),
    ]
    return Instance(
        iid, AREA, 3, "bonds.tips-breakeven-chained",
        instrument={"tips": tsec.master(), "nominal_treasury": nominal.master()},
        market={"settlement_date": iso(d1), "tips_clean_price": t_clean,
                "nominal_clean_price_32nds": to_32nds(n_clean, rng), "tips_face_held_usd": face,
                "holding_end_date": iso(d2), "cpi_u_nsa": table},
        question=("Both bonds trade for settlement on the settlement date at the quoted prices. Compute the TIPS's "
                  "real yield (real_yield), the nominal note's yield (nominal_yield) and the breakeven inflation "
                  "rate as nominal minus real yield in basis points (breakeven_bp). You buy the given face of the "
                  "TIPS on the settlement date and hold it to the holding end date: by how much does the "
                  "inflation compensation on your holding (its inflation-adjusted principal minus its face) grow "
                  "over that period (inflation_compensation_earned)?"),
        outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, variants),
        sources=[(f"answers: {VS} REAL_YIELD (TIPS) and YIELD_TO_MATURITY (note); breakeven = their difference; "
                  "INFLATION_COMPENSATION at the end date minus at the settlement date (each with that date's "
                  "CPI-U readings)"),
                 ("check: QuantLib BondFunctions.bondYield on both bonds; QuantLib USCPI 3-month-lag linear "
                  "fixings with exact-fraction Appendix B rounding for the index ratios")],
    )


for _t in (
    Template("bonds.portfolio-risk-chained", AREA, 4, build_portfolio,
             "book of Treasuries, TIPS, corporate, bill with shorts: market value, DV01, MV-weighted duration"),
    Template("bonds.treasury-hedge-chained", AREA, 3, build_hedge,
             "DV01 hedge of a corporate with a Treasury: hedge face, convexity residual, spread P&L, CS01"),
    Template("bonds.lot-tax-pnl-chained", AREA, 4, build_lots,
             "two premium lots, a coupon, a FIFO partial sale: adjusted basis per lot and realized gain"),
    Template("bonds.tips-breakeven-chained", AREA, 3, build_breakeven,
             "TIPS vs nominal note: real and nominal yields, breakeven, inflation compensation earned"),
):
    register(Template(_t.name, _t.area, _t.level, retrying(_t.build), _t.description))
