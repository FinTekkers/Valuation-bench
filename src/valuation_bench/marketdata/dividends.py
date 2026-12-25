"""Dividend rows from the issuers' own SEC filings.

No filing used here states a future ex-date, so every dividend row is a projection with
`scenario: true` and a note that says how its amount and date were set:
- a company: its `CommonStockDividendsPerShareDeclared` (XBRL) for the last single quarter that
  ended on or before the pricing date, repeated each quarter;
- a fund (an ETF trust such as SPY): a quarter of the distributions per unit for the last fiscal
  year that ended on or before the pricing date, from its annual report on sec.gov.
Ex-dates are set on the third Friday of each quarter's last month, after the pricing date and up to
the last expiry of the book's options on that underlying.
"""
from __future__ import annotations

import html
import json
import re
from datetime import date, timedelta
from decimal import Decimal

from .nport import DATA, SEC

CONCEPT = "CommonStockDividendsPerShareDeclared"
ANNUAL_FORMS = ("N-30D", "N-CSR")
EX_DATE_RULE = "ex-date set on the third Friday of the quarter's last month; no filing states it"


class DividendSourceError(Exception):
    pass


def concept_url(cik: int) -> str:
    return f"{DATA}/api/xbrl/companyconcept/CIK{cik:010d}/us-gaap/{CONCEPT}.json"


def filing_index_url(cik: int, accession: str) -> str:
    return f"{SEC}/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{accession}-index.htm"


def quarter_basis(concept: dict, as_of: date) -> dict | None:
    """The declared dividend for the last single quarter that ended on or before `as_of`.

    Quarterly and year-to-date facts overlap and repeat across filings: keep 80-100 day periods,
    one per (start, end), the latest filing winning."""
    best: dict[tuple[str, str], dict] = {}
    for f in concept.get("units", {}).get("USD/shares", []):
        if "start" not in f:
            continue
        start, end = date.fromisoformat(f["start"]), date.fromisoformat(f["end"])
        if not 80 <= (end - start).days <= 100 or end > as_of:
            continue
        key = (f["start"], f["end"])
        if key not in best or (f["filed"], f["accn"]) > (best[key]["filed"], best[key]["accn"]):
            best[key] = f
    if not best:
        return None
    return best[max(best, key=lambda k: k[1])]


def annual_report(submissions: dict, as_of: date) -> dict:
    """The fund's annual report for the last fiscal year that ended on or before `as_of`."""
    fye = submissions.get("fiscalYearEnd") or ""
    r = submissions["filings"]["recent"]
    best = None
    for i, form in enumerate(r["form"]):
        rep, filed = r["reportDate"][i], r["filingDate"][i]
        if (form in ANNUAL_FORMS and rep and rep[5:].replace("-", "") == fye
                and date.fromisoformat(rep) <= as_of
                and (best is None or (rep, filed) > (best["report_date"], best["filed"]))):
            best = {"form": form, "accession": r["accessionNumber"][i], "report_date": rep,
                    "filed": filed, "document": r["primaryDocument"][i]}
    if best is None:
        raise DividendSourceError(f"{submissions.get('name')}: no annual report ({'/'.join(ANNUAL_FORMS)}) "
                                  f"for a fiscal year ending {fye} on or before {as_of.isoformat()}")
    return best


def annual_report_url(cik: int, rep: dict) -> str:
    return f"{SEC}/Archives/edgar/data/{cik}/{rep['accession'].replace('-', '')}/{rep['document']}"


def fund_distributions(report_html: bytes) -> Decimal:
    """Distributions per unit for the report's own fiscal year: the first column of the financial
    highlights' total distributions line, else of its one "Less Distributions from" line."""
    text = html.unescape(re.sub(r"<[^>]+>", " ", report_html.decode("utf-8", "replace")))
    text = re.sub(r"\s+", " ", text)
    m = (re.search(r"Total distributions \( ?([\d.]+) ?\)", text, re.IGNORECASE)
         or re.search(r"Less Distributions from: Net investment income \( ?([\d.]+) ?\)", text))
    if not m:
        raise DividendSourceError("no distributions per unit in the annual report's financial highlights")
    return Decimal(m.group(1))


def third_fridays(after: date, until: date) -> list[date]:
    out = []
    y, m = after.year, ((after.month - 1) // 3 + 1) * 3
    while True:
        d = date(y, m, 15)
        d += timedelta(days=(4 - d.weekday()) % 7)
        if d > until:
            return out
        if d > after:
            out.append(d)
        y, m = (y + 1, 3) if m == 12 else (y, m + 3)


def company_rows(issuer: str, ticker: str, cik: int, concept_resp, priced_on: date, until: date):
    """(rows, note) for a company. `concept_resp` is the XBRL response; 404 means no facts at all."""
    url = concept_url(cik)
    if concept_resp.status == 404:
        return [], f"{issuer}: no {CONCEPT} facts in its XBRL filings ({url}), so no dividend rows."
    if concept_resp.status != 200:
        raise DividendSourceError(f"{url}: status {concept_resp.status}")
    basis = quarter_basis(json.loads(concept_resp.body), priced_on)
    if basis is None:
        return [], (f"{issuer}: no quarterly {CONCEPT} fact for a quarter ending by {priced_on.isoformat()}, "
                    "so no dividend rows.")
    amount = Decimal(str(basis["val"]))
    note = (f"Projected: {amount} per share is {issuer}'s dividend declared for the quarter "
            f"{basis['start']} to {basis['end']} ({basis['form']} {basis['accn']}, filed {basis['filed']}), "
            f"repeated each quarter; {EX_DATE_RULE}.")
    src = filing_index_url(cik, basis["accn"])
    return [{"kind": "dividend", "issuer": issuer, "ticker": ticker, "ex_date": d.isoformat(),
             "amount_per_share": amount, "scenario": True, "note": note, "source_url": src,
             "data_url": url} for d in third_fridays(priced_on, until)], None


def fund_rows(issuer: str, ticker: str, cik: int, rep: dict, distributions: Decimal,
              priced_on: date, until: date):
    amount = distributions / 4
    src = annual_report_url(cik, rep)
    note = (f"Projected: {amount} per unit is a quarter of the {distributions} distributions per unit "
            f"for the fiscal year ended {rep['report_date']} in the trust's annual report "
            f"({rep['form']} {rep['accession']}, filed {rep['filed']}); {EX_DATE_RULE}.")
    return [{"kind": "dividend", "issuer": issuer, "ticker": ticker, "ex_date": d.isoformat(),
             "amount_per_share": amount, "scenario": True, "note": note, "source_url": src}
            for d in third_fridays(priced_on, until)]
