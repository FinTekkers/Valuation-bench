"""Regime-change analyst templates (analyst track only, level 4): a rule or calendar that changed at a
date. The raw files cross the change; the model must notice it and apply the right regime on each side.
Nothing in the task names the change or the rule.

- ``bonds.missing-cpi-tips-analyst``: a TIPS trade file (synthetic trades in real TIPS at FedInvest
  end-of-day prices) settling from October 2025 to February 2026, the CPI-U NSA series exactly as BLS
  publishes it (October 2025 is a dash with footnote X) and FiscalData's original-issue records of the
  TIPS. Report: reference CPI, index ratio, inflation-adjusted principal and accrued interest for five
  trades (before, inside and after the window whose reference CPI needs October 2025), and the file's
  net settlement cash.
- ``bonds.juneteenth-settlement-analyst``: two OMS blotters of Treasury-note trades (synthetic trades in
  real notes at FedInvest end-of-day prices), 14-21 June 2021 and 13-21 June 2022. Report: regular
  settlement date, accrued interest at settlement and invoice amount for six trades, and each blotter's
  net cash. The SIFMA holiday list is not given.

Primary sources (fetched 18 Dec 2026; quoted):

A. October 2025 CPI-U.
  - BLS, CPI release schedule (https://www.bls.gov/bls/2025-lapse-revised-release-dates.htm): October 2025
    CPI "Canceled": "BLS could not collect October 2025 reference period survey data due to a lapse in
    appropriations. BLS is unable to retroactively collect these data." November 2025 CPI released
    Thursday, December 18, 2025.
  - BLS FAQ (https://www.bls.gov/cpi/additional-resources/2025-federal-government-shutdown-impact-cpi-faq.htm):
    "BLS did not issue an October 2025 CPI news release." "For most CPI series, October 2025 indexes were
    not published." Missing data appear as a dash with footnote X, "Data unavailable due to the 2025 lapse
    in appropriations" (download.bls.gov/pub/time.series/cu/cu.footnote; the data file row is
    ``CUUR0000SA0  2025  M10  -  X``).
  - 31 CFR 356 Appendix B, I.B.4(iv) (https://www.law.cornell.edu/cfr/text/31/appendix-B_to_part_356):
    "If the CPI for a particular month is not reported by the last day of the following month, we will
    announce an index number based on the last available twelve-month change in the CPI." (a) "CPI_M =
    CPI_M-1 x [CPI_M-1 / CPI_M-13]^(1/12)"; (c) "we will use that number for all subsequent calculations
    that rely on the month's index number. We will not replace it with the actual CPI when it is reported".
    I.B.3: the Ref CPI for the first day of month M is the CPI of month M-3, other days interpolated
    linearly, "Ref CPI_Date = Ref CPI_M + (t-1)/D [Ref CPI_M+1 - Ref CPI_M]"; "we truncate calculations
    with regard to the Ref CPI and the Index Ratio for a specific date to six decimal places, and round to
    five decimal places".
  - Treasury, 26 Nov 2025 (https://www.treasurydirect.gov/instit/annceresult/press/preanre/2025/SPL_20251126_1.pdf):
    "the index number for October 2025 is 325.604. Treasury will base its calculations of its payment
    obligations that rely on October 2025 CPI on this index number. [...] Treasury will not replace this
    index number even if BLS subsequently reports actual CPI for October 2025."
    324.800 x (324.800 / 315.301)^(1/12) = 325.60438 -> 325.604.
  - Treasury Ref CPI / index ratio tables (tipscpi/2025/CPI_20251126.pdf, CPI_20251218.pdf): Ref CPI
    15 Dec 2025 325.16310, 1 Jan 2026 325.60400, 2 Jan 2026 325.55619; 912810FD5 index ratio 2.01041
    (15 Dec), 2.01284 (2 Jan); 91282CPH8 1.00646 (2 Jan). The tests anchor on these.

B. Juneteenth (19 June; federal holiday from 17 June 2021).
  - Federal Reserve Board, 17 Jun 2021 (https://www.federalreserve.gov/newsevents/pressreleases/other20210617b.htm):
    the Board's offices close Friday 18 June 2021, but Federal Reserve financial services "will operate
    normally on Friday, June 18, and Monday, June 21", as when any federal holiday falls on a Saturday.
  - NY Fed, 18 Jun 2021 (https://www.newyorkfed.org/markets/opolicy/operating_policy_210617): "In light
    of the new federal holiday, Juneteenth National Independence Day, falling on a Saturday in 2021, the
    Securities Industry and Financial Markets Association (SIFMA) is not recommending a fixed income
    market close and U.S. dollar funding markets are expected to be open."
  - SIFMA, 14 Jul 2021, "SIFMA Revises 2022 Fixed Income Market Close Recommendations in the U.S. to
    Include Full Close for Juneteenth National Independence Day" (sifma.org press release; text via
    mondovisione.com): a full close on Monday, June 20, 2022 (19 June 2022 is a Sunday); "Going forward,
    Juneteenth National Independence Day will be incorporated into our holiday schedule." SIFMA 2023: "a
    full market close on Monday, June 19, 2023"; 2024: Wednesday June 19; holiday schedule page
    (sifma.org/resources/general/holiday-schedule): 2026 Friday June 19, 2027 Friday June 18 (published
    17 Dec 2026), 2028 Monday June 19.
  - FedInvest (TreasuryDirect) published prices for 18 June 2021 and none for 20 June 2022 (empty CSV).

FinTekkers behaviour (live valuation-service, 18 Dec 2026, VS d25302f):
  - CPI gap: correct. With October 2025 absent from the readings it fills 325.604 by the Appendix B
    fallback (VS-163, LM-496) and warns; REFERENCE_CPI and INDEX_RATIO match Treasury's published tables
    on every business day checked (1 Dec 2025 - 17 Feb 2026). Settling on a holiday (1 Jan 2026) rolls to
    the next business day (2 Jan), as for any request.
  - Juneteenth: correct. US_SIFMA (data/calendars/sifma_us_bond.csv v2026.1) is a dated list: no close
    in 2021 (trade 17 Jun 2021 settles T+1 18 Jun), 20 Jun 2022 closed (trade 17 Jun 2022 settles 21 Jun).
    Its 2027-06-18 row is still marked "projected from SIFMA rules"; SIFMA has since published that date.

Ground truth (``answers``): valuation-service (REFERENCE_CPI, INDEX_RATIO, INFLATION_ADJUSTED_PRINCIPAL,
ACCRUED_INTEREST, MARKET_VALUE; for B the settlement date it computes from the trade date, T+1 US_SIFMA).
``check``: our own code from the raw files (A: Appendix B fallback in Decimal, QuantLib USCPI lagged
linear fixings with exact-fraction rounding, QuantLib accrued; B: numpy busday_offset over our own SIFMA
list, QuantLib accrued, exact-fraction invoices).

Stated: report definitions (settlement amount = clean price plus accrued, inflation-adjusted for TIPS,
each part rounded to the cent; buys positive). Unstated: the reference-CPI rule and rounding, the October 2025
contingency, regular T+1 settlement, the SIFMA calendar, act/act accrual, 32nds.
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import math
import random
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from functools import cache
from pathlib import Path

import QuantLib as ql

from .. import fintekkers as fk
from ..core import DataFile, Instance, Output, Template, register
from .bonds import Redraw, ab, add_months, iso, keep_distinct, np_busday, qd, ql_bond, retrying
from .bonds_hard import SIFMA, vs_value
from .desk_analyst import frac_text, price_text
from .soma_analyst import tips_records, tips_text

AREA = "bonds"
VS = fk.SERVICE
DATA = Path(__file__).resolve().parents[1] / "data"
RI, RC, AI, MV, IAP = "INDEX_RATIO", "REFERENCE_CPI", "ACCRUED_INTEREST", "MARKET_VALUE", "INFLATION_ADJUSTED_PRINCIPAL"


@cache
def prices() -> dict:
    """FedInvest END OF DAY prices (and the notes' dated dates) frozen in data/regime."""
    return json.loads(gzip.decompress((DATA / "regime" / "fedinvest_eod.json.gz").read_bytes()))


def eod(d: date, cusip: str) -> Fraction:
    return Fraction(prices()["eod"][iso(d)][cusip])


def exec_price(rng: random.Random, d: date, cusip: str) -> Fraction:
    """A fill near the day's FedInvest END OF DAY price, on the 1/256 grid."""
    return round(eod(d, cusip) * 256) / Fraction(256) + Fraction(rng.randint(-3, 3), 256)


def money(x: Fraction) -> float:
    """Rounded to the cent, half up."""
    return float(Fraction(math.floor(x * 100 + Fraction(1, 2)), 100))


def r5(x: Fraction) -> Fraction:
    """31 CFR 356 App. B: truncate to six decimals, round to five."""
    t6 = Fraction(math.floor(x * 10**6), 10**6)
    return Fraction(math.floor(t6 * 10**5 + Fraction(1, 2)), 10**5)


# ================================================================== A. the missing October 2025 CPI

CPI_FILE = "cu.data.1.AllItems.CUUR0000SA0.txt"
CPI_DESC = ("BLS CPI-U, U.S. city average, all items, not seasonally adjusted: the series CUUR0000SA0 rows "
            "of download.bls.gov/pub/time.series/cu/cu.data.1.AllItems, January 2024 on, as published")
FOOT_DESC = "BLS footnote codes for the cu.data files (download.bls.gov/pub/time.series/cu/cu.footnote)"
TIPS_DESC = "FiscalData Treasury auctions (auctions_query) original-issue records of the TIPS in the trade file"
TRADES_DESC = "the desk's TIPS trade file (OMS export)"
TIPS_REPORT = date(2026, 2, 27)
TIPS_TRADE_DATES = tuple(date.fromisoformat(d) for d in (
    "2025-10-15", "2025-10-29", "2025-11-13", "2025-11-26", "2025-12-10", "2025-12-17", "2025-12-30",
    "2026-01-08", "2026-01-14", "2026-01-28", "2026-02-10", "2026-02-24"))
OCT25 = (2025, 10)


def cpi_lines() -> list[str]:
    """The BLS rows (CRLF kept) of CUUR0000SA0 from January 2024 to the last month out by TIPS_REPORT."""
    lines = (DATA / "soma" / "cu.data.1.AllItems.CUUR0000SA0").read_bytes().decode().split("\n")
    keep = [lines[0]]
    for ln in lines[1:]:
        p = ln.split("\t")
        if len(p) < 4:
            continue
        y, per = int(p[1]), p[2]
        if per == "M13":
            if y < TIPS_REPORT.year:
                keep.append(ln)
            continue
        m = int(per[1:])
        if date(y + m // 12, m % 12 + 1, 15) <= TIPS_REPORT:  # each month comes out mid next month
            keep.append(ln)
    return keep


def bls_cpi() -> dict[tuple[int, int], Decimal | None]:
    """Month -> CPI-U as published; None where BLS shows a dash."""
    out = {}
    for ln in cpi_lines()[1:]:
        p = [x.strip() for x in ln.split("\t")]
        if p[2] != "M13":
            out[(int(p[1]), int(p[2][1:]))] = None if p[3] == "-" else Decimal(p[3])
    return out


def appendix_b_fill(cpi: dict) -> dict[tuple[int, int], Decimal]:
    """Each unreported month M: CPI(M-N) x [CPI(M-N) / CPI(M-N-12)]^(N/12), to 3 decimals (31 CFR 356 App. B
    I.B.4(iv); the CPI's own precision, as Treasury announced 325.604)."""
    out = {}
    for ym in sorted(cpi):
        v = cpi[ym]
        if v is None:
            n, last = 1, add_months(date(*ym, 1), -1)
            while cpi.get((last.year, last.month)) is None:
                n, last = n + 1, add_months(last, -1)
            a = cpi[(last.year, last.month)]
            b = cpi[(last.year - 1, last.month)]
            v = (a * (a / b) ** (Decimal(n) / 12)).quantize(Decimal("0.001"), ROUND_HALF_UP)
        out[ym] = v
    return out


def ref_cpi(d: date, cpi: dict, lag: int = 3, interp: bool = True) -> Fraction:
    """Treasury's Ref CPI for d (App. B I.B.3), exact fractions; any missing month raises KeyError."""
    m0 = add_months(date(d.year, d.month, 1), -lag)
    a = Fraction(str(cpi[(m0.year, m0.month)]))
    if not interp:
        return r5(a)
    m1 = add_months(m0, 1)
    b = Fraction(str(cpi[(m1.year, m1.month)]))
    days = (add_months(date(d.year, d.month, 1), 1) - date(d.year, d.month, 1)).days
    return r5(a + Fraction(d.day - 1, days) * (b - a))


def tips_ticker(rec: dict) -> str:
    m = date.fromisoformat(rec["maturity_date"])
    return f"TII {frac_text(float(rec['int_rate']))} {m.strftime('%m/%d/%y')}"


def build_missing_cpi(rng: random.Random, iid: str) -> Instance:
    hol = set(SIFMA)
    pre = [d for d in TIPS_TRADE_DATES if d < date(2025, 11, 30)]
    gap = [d for d in TIPS_TRADE_DATES if date(2025, 11, 30) <= d < date(2026, 1, 31)]
    post = [d for d in TIPS_TRADE_DATES if d >= date(2026, 1, 31)]
    days = sorted(rng.sample(pre, 3) + rng.sample(gap, 4) + rng.sample(post, 2))
    universe = sorted(prices()["tips"])
    recs = tips_records()
    trades = []
    for i, td in enumerate(days):
        c = rng.choice(universe)
        sd = np_busday(td, 1, hol)
        side = "SELL" if i > 1 and rng.random() < 0.3 else "BUY"
        face = rng.choice([1, 2, 2.5, 3, 5, 7.5, 10, 15, 20, 25]) * 1_000_000
        trades.append({"id": f"TP{rng.randint(1000, 9999)}{i}", "trade": td, "settle": sd, "side": side, "cusip": c,
                       "face": int(face), "price": exec_price(rng, td, c), "rec": recs[c]})
    if len({t["cusip"] for t in trades}) < 5:
        raise Redraw("too few distinct TIPS")
    cpi = bls_cpi()
    published = {k: v for k, v in cpi.items() if v is not None}
    filled = appendix_b_fill(cpi)

    # FinTekkers: every trade valued at its settlement date, October 2025 left out (as BLS has it)
    replies = {}
    for t in trades:
        rec = t["rec"]
        replies[t["id"]] = vs_value({
            "product_type": "TIPS", "coupon": float(rec["int_rate"]), "frequency": 2, "day_count": "ACT_ACT_ICMA",
            "issue_date": rec["dated_date"], "maturity_date": rec["maturity_date"], "settlement": iso(t["settle"]),
            "clean_price": float(t["price"]), "face": float(t["face"]),
            "base_cpi": float(r5(Fraction(rec["ref_cpi_on_dated_date"]))),
            "cpi": [[y, m, float(v)] for (y, m), v in sorted(published.items())],
            "measures": [RC, RI, IAP, AI, MV]})

    # sample: one before the window, two inside (December and January), one after, one more
    def pick(lo, hi, exclude=()):
        pool = [t for t in trades if lo <= t["settle"] <= hi and t["settle"] not in exclude
                and fk.measure(replies[t["id"]], AI) > 0]  # not settling on a coupon date
        if not pool:
            raise Redraw("no trade to sample in a window")
        return rng.choice(pool)
    s = [pick(date(2025, 10, 1), date(2025, 11, 30)), pick(date(2025, 12, 1), date(2025, 12, 31)),
         pick(date(2026, 1, 1), date(2026, 1, 31)), pick(date(2026, 2, 1), date(2026, 2, 28))]
    s.append(pick(date(2025, 10, 1), date(2026, 2, 28), exclude={x["settle"] for x in s}))
    s.sort(key=lambda t: t["trade"])
    sign = {"BUY": 1, "SELL": -1}

    answers, outputs = {}, []
    for t in s:
        k, rep = t["id"].lower(), replies[t["id"]]
        answers[f"ref_cpi_{k}"] = fk.measure(rep, RC)
        answers[f"index_ratio_{k}"] = fk.measure(rep, RI)
        answers[f"adj_principal_{k}"] = fk.measure(rep, IAP) * t["face"] / 100
        answers[f"accrued_{k}"] = fk.measure(rep, AI)
        outputs += [Output(f"ref_cpi_{k}", "index", ab(0.000005), f"reference CPI for trade {t['id']}'s settlement date"),
                    Output(f"index_ratio_{k}", "ratio", ab(0.000005), f"index ratio of trade {t['id']}'s TIPS at its settlement"),
                    Output(f"adj_principal_{k}", "USD", ab(0.01),
                           f"inflation-adjusted principal of the face traded in {t['id']}, at settlement"),
                    Output(f"accrued_{k}", "USD", ab(0.01), f"accrued interest the buyer pays in trade {t['id']}")]
    answers["net_settlement_cash"] = sum(sign[t["side"]] * fk.measure(replies[t["id"]], MV) for t in trades)
    outputs.append(Output("net_settlement_cash", "USD", ab(0.05),
                          "sum over every trade in the file of its settlement amount, buys positive, sells negative"))

    # check: QuantLib USCPI lagged linear fixings over the Appendix-B-filled table; QuantLib accrued
    idx = ql.USCPI()
    idx.clearFixings()
    for (y, m), v in filled.items():
        idx.addFixing(ql.Date(1, m, y), float(v))

    def q_ref(d):
        ql.Settings.instance().evaluationDate = qd(d)
        return r5(Fraction(ql.CPI.laggedFixing(idx, qd(d), ql.Period(3, ql.Months), ql.CPI.Linear)))

    def q_accrued(t):
        rec = t["rec"]
        b = ql_bond(float(rec["int_rate"]), date.fromisoformat(rec["maturity_date"]), t["settle"], "act/act-icma")
        return Fraction(b.accruedAmount(qd(t["settle"])))

    check, cash = {}, Fraction(0)
    for t in trades:
        rc = q_ref(t["settle"])
        ratio = r5(rc / r5(Fraction(t["rec"]["ref_cpi_on_dated_date"])))
        acc = t["face"] * q_accrued(t) / 100 * ratio
        cash += sign[t["side"]] * Fraction(money(Fraction(t["face"]) * t["price"] / 100 * ratio) + money(acc))
        k = t["id"].lower()
        if f"ref_cpi_{k}" in answers:
            check.update({f"ref_cpi_{k}": float(rc), f"index_ratio_{k}": float(ratio),
                          f"adj_principal_{k}": float(t["face"] * ratio), f"accrued_{k}": float(acc)})
    idx.clearFixings()
    check["net_settlement_cash"] = float(cash)

    # variants: our own Appendix B arithmetic with the wrong regime
    def alt(cpi_map, lag=3, interp=True, adj_acc=True, adj_px=True):
        out, cash = {}, Fraction(0)
        for t in trades:
            try:
                rc = ref_cpi(t["settle"], cpi_map, lag, interp)
            except (KeyError, TypeError):
                return {k: v for k, v in out.items() if k != "net_settlement_cash"}
            base = r5(Fraction(t["rec"]["ref_cpi_on_dated_date"]))
            ratio = r5(rc / base)
            acc = t["face"] * q_accrued(t) / 100 * (ratio if adj_acc else 1)
            cash += sign[t["side"]] * Fraction(money(t["face"] * t["price"] / 100 * (ratio if adj_px else 1)) + money(acc))
            k = t["id"].lower()
            if f"ref_cpi_{k}" in answers:
                out.update({f"ref_cpi_{k}": float(rc), f"index_ratio_{k}": float(ratio),
                            f"adj_principal_{k}": float(t["face"] * ratio), f"accrued_{k}": float(acc)})
        out["net_settlement_cash"] = float(cash)
        return out

    sep, aug, nov = filled[(2025, 9)], filled[(2025, 8)], filled[(2025, 11)]
    full = {**published, **{k: v for k, v in filled.items() if k not in published}}

    def with_oct(v):
        return {**published, OCT25: v}
    sep24 = published[(2024, 9)]
    variants = {
        "october-interpolated": alt(with_oct((sep + nov) / 2)),
        "september-carried-forward": alt(with_oct(sep)),
        "october-zero": alt(with_oct(Decimal(0))),
        "last-monthly-change": alt(with_oct((sep * sep / aug).quantize(Decimal("0.001"), ROUND_HALF_UP))),
        "fallback-unrounded": alt(with_oct(sep * (sep / sep24) ** (Decimal(1) / 12))),
        "lag-2-months": alt(full, lag=2),
        "no-interpolation": alt(full, interp=False),
        "accrued-not-adjusted": {k: v for k, v in alt(full, adj_acc=False).items() if k.startswith(("accrued", "net"))},
        "price-not-adjusted": {"net_settlement_cash": alt(full, adj_px=False)["net_settlement_cash"]},
    }

    files = [DataFile("tips_trades.csv", tips_csv(trades, rng), TRADES_DESC),
             DataFile(CPI_FILE, "\n".join(cpi_lines()) + "\n", CPI_DESC),
             DataFile("cu.footnote.txt", (DATA / "regime" / "cu.footnote").read_bytes(), FOOT_DESC),
             DataFile("fiscaldata_tips_auctions.json", tips_text({t["cusip"] for t in trades}), TIPS_DESC)]
    ids = ", ".join(t["id"] for t in s)
    question = (
        f"Settlement report for the desk's TIPS trades (tips_trades.csv), prepared on {TIPS_REPORT:%d %B %Y} from "
        "the raw files: the trade file, BLS's CPI-U series and FiscalData's original-issue records of the TIPS. "
        f"For trades {ids}, at each trade's settlement date, give the reference CPI (ref_cpi_<id>), the index "
        "ratio (index_ratio_<id>), the inflation-adjusted principal of the face traded (adj_principal_<id>, USD) "
        "and the accrued interest the buyer pays (accrued_<id>, USD), with <id> the trade id in lower case. "
        "Then give the net settlement cash of the whole file (net_settlement_cash, USD): the sum over every trade "
        "of its settlement amount (the inflation-adjusted principal amount at the clean price plus the "
        "inflation-adjusted accrued interest, on the face traded, each rounded to the cent), buys positive and sells negative. Use Treasury's own rules for "
        "the figures Treasury pays and settles on.")
    return Instance(
        iid, AREA, 4, "bonds.missing-cpi-tips-analyst",
        instrument={"portfolio": "US Treasury Inflation-Protected Securities trading account",
                    "files": [f.name for f in files]},
        market={"report_date": iso(TIPS_REPORT), "trade_file_settlement": "Settle Date column as booked"},
        question=question, outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, {k: v for k, v in variants.items() if v}),
        sources=[(f"answers: {VS} {RC}, {RI}, {IAP} (per 100, x face), {AI} and {MV} (settlement amount) per "
                  "trade at its booked settlement date, CPI readings as BLS published them (October 2025 absent: "
                  "the service fills Treasury's 31 CFR 356 App. B fallback 325.604, VS-163/LM-496); FiscalData "
                  "ref_cpi_on_dated_date as the base CPI. FinTekkers matches Treasury's published Ref CPI and "
                  "index ratios (TreasuryDirect CPI_20251126/CPI_20251218) across the gap"),
                 ("check: own App. B fallback in Decimal (324.800 x (324.800/315.301)^(1/12) -> 325.604, Treasury "
                  "SPL_20251126_1); QuantLib CPI.laggedFixing (USCPI, 3-month lag, linear) with exact-fraction "
                  "truncate-6/round-5; QuantLib FixedRateBond.accruedAmount x ratio; exact-fraction cash")],
        tracks=["analyst"], files=files,
    )


def tips_csv(trades, rng: random.Random) -> str:
    out = io.StringIO()
    out.write("# SYNTHETIC TRADES for a benchmark: real TIPS, prices near TreasuryDirect FedInvest end of day; "
              "Price is the clean real price per 100 original principal\n")
    w = csv.writer(out, lineterminator="\n")
    w.writerow(["Trade ID", "Trade Date", "Settle Date", "Side", "CUSIP", "Security", "Original Face", "Price"])
    for t in sorted(trades, key=lambda t: (t["trade"], t["id"])):
        w.writerow([t["id"], t["trade"].strftime("%m/%d/%Y"), t["settle"].strftime("%m/%d/%Y"), t["side"],
                    t["cusip"], tips_ticker(t["rec"]), f"{t['face']:,}", price_text(t["price"], rng)])
    return out.getvalue()


# ================================================================== B. Juneteenth settlement

# SIFMA US bond-market full closes on Juneteenth (see the module docstring): none in 2021, then the
# observed weekday. Our own list, independent of valuation-service's calendar file.
JUNETEENTH_CLOSE = {2021: None, 2022: date(2022, 6, 20), 2023: date(2023, 6, 19), 2024: date(2024, 6, 19),
                    2025: date(2025, 6, 19), 2026: date(2026, 6, 19), 2027: date(2027, 6, 18), 2028: date(2028, 6, 19)}
BLOTTER_DAYS = {2021: tuple(date(2021, 6, d) for d in (14, 15, 16, 17, 18, 21)),
                2022: tuple(date(2022, 6, d) for d in (13, 14, 15, 16, 17, 21))}
KEY_DAYS = {2021: (date(2021, 6, 17), date(2021, 6, 18)), 2022: (date(2022, 6, 16), date(2022, 6, 17))}
BLOTTER_DESC = "OMS trade blotter export, Treasury desk, June {y}"


def own_holidays(year: int, juneteenth: str = "sifma") -> set[date]:
    """SIFMA closes for `year`: the June closes from JUNETEENTH_CLOSE; the rest from bonds_hard.SIFMA."""
    base = {d for d in SIFMA if d.year == year and not (d.month == 6 and 17 <= d.day <= 21)}
    if juneteenth == "sifma" and JUNETEENTH_CLOSE[year]:
        base.add(JUNETEENTH_CLOSE[year])
    elif juneteenth == "federal":  # the federal observed day, also in 2021
        jd = date(year, 6, 19)
        base.add(jd - timedelta(1) if jd.weekday() == 5 else jd + timedelta(1) if jd.weekday() == 6 else jd)
    elif juneteenth == "friday":  # a weekend holiday moved to the Friday before, whatever the day
        jd = date(year, 6, 19)
        base.add(jd - timedelta(jd.weekday() - 4) if jd.weekday() >= 5 else jd)
    return base


def settle_on(td: date, hol, lag: int = 1) -> date:
    return np_busday(td, lag, hol)


def note_ok(n: dict, settle: date) -> bool:
    """A regular coupon period at settlement (dated before the previous coupon) and not maturing soon."""
    mat = date.fromisoformat(n["maturity"])
    eom = mat.day == (add_months(mat, 1).replace(day=1) - timedelta(1)).day
    k, prev = 0, mat
    while prev > settle:
        k += 1
        prev = add_months(mat, -6 * k, eom)
    return date.fromisoformat(n["dated"]) <= prev and (mat - settle).days > 200 and prev != settle


def build_juneteenth(rng: random.Random, iid: str) -> Instance:
    notes = prices()["notes"]
    trades = []
    for y in (2021, 2022):
        hol = own_holidays(y)
        days = list(KEY_DAYS[y]) + rng.sample([d for d in BLOTTER_DAYS[y] if d not in KEY_DAYS[y]], 3)
        days += [rng.choice(KEY_DAYS[y])]
        for i, td in enumerate(sorted(days)):
            sd = settle_on(td, hol)
            pool = [c for c in prices()["notes_by_year"][str(y)] if note_ok(notes[c], sd)]
            c = rng.choice(pool)
            face = rng.choice([1, 2, 3, 5, 10, 15, 20, 25, 50]) * 1_000_000
            trades.append({"id": f"{y % 100}{rng.randint(100, 999)}{i}", "year": y, "trade": td, "side":
                           "SELL" if rng.random() < 0.35 else "BUY", "cusip": c, "face": face,
                           "price": exec_price(rng, td, c), "note": notes[c]})
    if len({t["id"] for t in trades}) < len(trades):
        raise Redraw("duplicate trade id")
    sign = {"BUY": 1, "SELL": -1}

    replies = {}
    for t in trades:
        n = t["note"]
        rep = fk.value({"product_type": "TREASURY_NOTE", "coupon": float(Decimal(n["rate"]) * 100), "frequency": 2,
                        "day_count": "ACT_ACT_ICMA", "issue_date": n["dated"], "maturity_date": n["maturity"],
                        "trade_date": iso(t["trade"]), "settlement_lag": 1, "clean_price": float(t["price"]),
                        "face": float(t["face"]), "measures": [AI, MV]})
        if not rep.get("settlement_date"):
            raise fk.ServiceError(f"valuation-service returned no settlement date: {rep}")
        replies[t["id"]] = rep

    sample = [t for t in trades if t["trade"] in KEY_DAYS[t["year"]]]
    sample = [next(t for t in sample if t["trade"] == d) for y in (2021, 2022) for d in KEY_DAYS[y]]
    others = [t for t in trades if t not in sample]
    sample += rng.sample(others, 2)
    sample.sort(key=lambda t: (t["trade"], t["id"]))

    answers, outputs = {}, []
    for t in sample:
        k, rep = t["id"], replies[t["id"]]
        answers[f"settle_{k}"] = rep["settlement_date"]
        answers[f"accrued_{k}"] = fk.measure(rep, AI)
        answers[f"invoice_{k}"] = fk.measure(rep, MV)
        outputs += [Output(f"settle_{k}", "date", ab(0.5), f"settlement date of trade {k} (regular settlement)"),
                    Output(f"accrued_{k}", "USD", ab(0.01), f"accrued interest at settlement on trade {k}'s face"),
                    Output(f"invoice_{k}", "USD", ab(0.01), f"invoice (settlement) amount of trade {k}")]
    for y in (2021, 2022):
        answers[f"net_cash_{y}"] = sum(sign[t["side"]] * fk.measure(replies[t["id"]], MV)
                                       for t in trades if t["year"] == y)
        outputs.append(Output(f"net_cash_{y}", "USD", ab(0.05),
                              f"the {y} blotter's net invoice amount: buys positive, sells negative"))

    def compute(cal21="sifma", cal22="sifma", lag=1, clean=False, at_trade=False, eom=True):
        out = {}
        for y in (2021, 2022):
            hol = own_holidays(y, cal21 if y == 2021 else cal22)
            net = Fraction(0)
            for t in (t for t in trades if t["year"] == y):
                n = t["note"]
                sd = settle_on(t["trade"], hol, lag)
                ad = t["trade"] if at_trade else sd
                cpn, mat = Decimal(n["rate"]) * 100, date.fromisoformat(n["maturity"])
                if eom:
                    acc = Fraction(ql_bond(float(cpn), mat, ad, "act/act-icma").accruedAmount(qd(ad))) * t["face"] / 100
                else:  # coupon dates on the maturity's day of month, not the month end
                    k = 0
                    while add_months(mat, -6 * k) > ad:
                        k += 1
                    prv, nxt = add_months(mat, -6 * k), add_months(mat, -6 * (k - 1))
                    acc = Fraction(cpn) / 200 * Fraction((ad - prv).days, (nxt - prv).days) * t["face"]
                inv = Fraction(money(t["face"] * t["price"] / 100) + (0 if clean else money(acc)))
                net += sign[t["side"]] * inv
                if f"settle_{t['id']}" in answers:
                    out.update({f"settle_{t['id']}": iso(sd), f"accrued_{t['id']}": float(acc),
                                f"invoice_{t['id']}": float(inv)})
            out[f"net_cash_{y}"] = float(net)
        return out

    check = compute()
    variants = {
        "juneteenth-2021-closed": compute(cal21="federal"),
        "juneteenth-2022-not-observed": compute(cal22="none"),
        "juneteenth-2022-observed-friday": compute(cal22="friday"),
        "settle-T+2": compute(lag=2),
        "no-end-of-month-rule": {k: v for k, v in compute(eom=False).items() if not k.startswith("settle")},
        "clean-invoice": {k: v for k, v in compute(clean=True).items() if k.startswith(("invoice", "net"))},
        "accrued-to-trade-date": {k: v for k, v in compute(at_trade=True).items() if not k.startswith("settle")},
    }
    files = [DataFile(f"blotter_{y}-06.csv", blotter_csv([t for t in trades if t["year"] == y], rng, y),
                      BLOTTER_DESC.format(y=y)) for y in (2021, 2022)]
    ids = ", ".join(t["id"] for t in sample)
    question = (
        "A Treasury desk's two June blotters (blotter_2021-06.csv and blotter_2022-06.csv) were exported before "
        "settlement dates were assigned; every trade is for regular settlement in the US Treasury market. For "
        f"trades {ids} give the settlement date (settle_<id>), the accrued interest on the face traded at "
        "settlement (accrued_<id>, USD) and the invoice amount (invoice_<id>, USD: principal amount at the clean "
        "price plus accrued interest, on the face traded, each rounded to the cent), with <id> the trade id. Then give each blotter's net "
        "cash (net_cash_2021 and net_cash_2022, USD): the sum of its invoice amounts, buys positive and sells "
        "negative.")
    return Instance(
        iid, AREA, 4, "bonds.juneteenth-settlement-analyst",
        instrument={"portfolio": "US Treasury notes trading account", "files": [f.name for f in files]},
        market={"settlement": "regular", "prices": "Price column: clean, per 100 face (decimal or 32nds)"},
        question=question, outputs=outputs, answers=answers, check=check,
        variants=keep_distinct(outputs, answers, {k: v for k, v in variants.items() if v}),
        sources=[(f"answers: {VS} settlement date from the trade date (settlement_convention T+1, US_SIFMA, a "
                  f"dated holiday list: no Juneteenth close in 2021, 20 Jun 2022 closed), {AI} and {MV} (invoice) "
                  "at that settlement"),
                 ("check: numpy busday_offset over our own SIFMA list (Fed/NY Fed 17-18 Jun 2021: no close in "
                  "2021; SIFMA 14 Jul 2021: full close Mon 20 Jun 2022), QuantLib FixedRateBond.accruedAmount, "
                  "exact-fraction invoices")],
        tracks=["analyst"], files=files,
    )


def blotter_csv(trades, rng: random.Random, y: int) -> str:
    out = io.StringIO()
    out.write(f"# SYNTHETIC TRADES for a benchmark: real US Treasury notes, prices near TreasuryDirect FedInvest "
              f"end of day, June {y}\n")
    w = csv.writer(out, lineterminator="\n")
    w.writerow(["TradeID", "TradeDate", "Side", "CUSIP", "Security", "Quantity", "Price", "SettleType", "SettleDate"])
    for t in sorted(trades, key=lambda t: (t["trade"], t["id"])):
        n = t["note"]
        mat = date.fromisoformat(n["maturity"])
        sec = f"T {frac_text(float(Decimal(n['rate']) * 100))} {mat.strftime('%m/%d/%y')}"
        w.writerow([t["id"], t["trade"].strftime("%m/%d/%Y"), t["side"], t["cusip"], sec, t["face"],
                    price_text(t["price"], rng), "REG", ""])
    return out.getvalue()


TEMPLATES = [
    register(Template("bonds.missing-cpi-tips-analyst", AREA, 4, retrying(build_missing_cpi),
                      "TIPS settlement report across the unpublished October 2025 CPI-U (31 CFR 356 App. B fallback)")),
    register(Template("bonds.juneteenth-settlement-analyst", AREA, 4, retrying(build_juneteenth),
                      "Treasury blotters around Juneteenth 2021 (no SIFMA close) and 2022 (closed Mon 20 Jun)")),
]
