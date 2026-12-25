"""Form N-PORT on EDGAR: find a fund's filing for a report date and parse its holdings.

The parsed holdings keep CUSIPs and ISINs, because matching an option to its share row needs them;
`build` drops them before anything is written.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

SEC = "https://www.sec.gov"
DATA = "https://data.sec.gov"
FORM = "NPORT-P"


class FilingNotFound(Exception):
    pass


@dataclass(frozen=True)
class Filing:
    cik: str
    accession: str
    report_date: str
    filed: str

    @property
    def folder(self) -> str:
        return f"{SEC}/Archives/edgar/data/{int(self.cik)}/{self.accession.replace('-', '')}"

    @property
    def xml_url(self) -> str:
        return f"{self.folder}/primary_doc.xml"

    @property
    def headers_url(self) -> str:
        return f"{self.folder}/{self.accession}-index-headers.html"


@dataclass
class Holdings:
    series_id: str
    series_name: str
    report_date: str
    stocks: list[dict] = field(default_factory=list)
    options: list[dict] = field(default_factory=list)
    treasuries: list[dict] = field(default_factory=list)


def submissions_url(cik: str) -> str:
    return f"{DATA}/submissions/CIK{int(cik):010d}.json"


def submissions_page_url(name: str) -> str:
    return f"{DATA}/submissions/{name}"


def candidates(pages: list[dict], cik: str, as_of: date, form: str = FORM) -> list[Filing]:
    """Every `form` filing with this report date, in the order EDGAR lists them."""
    out = []
    for page in pages:
        cols = page["filings"]["recent"] if "filings" in page else page
        for i, f in enumerate(cols["form"]):
            if f == form and cols["reportDate"][i] == as_of.isoformat():
                out.append(Filing(cik, cols["accessionNumber"][i], cols["reportDate"][i], cols["filingDate"][i]))
    return out


def series_of(headers_html: bytes) -> set[str]:
    return set(re.findall(r"<SERIES-ID>\s*(S\d{9})", headers_html.decode("latin-1")))


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el, name):
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _text(el, *path) -> str:
    for name in path:
        if el is None:
            return ""
        el = _child(el, name)
    return (el.text or "").strip() if el is not None else ""


def _ids(el) -> dict[str, str]:
    """`cusip`, `isin`, `ticker` and `other` identifiers of a holding or a reference instrument."""
    out = {}
    cusip = _text(el, "cusip")
    if cusip and cusip.upper() != "N/A":
        out["cusip"] = cusip
    ids = _child(el, "identifiers")
    for c in ids if ids is not None else []:
        v = c.get("value", "").strip()
        if v and v.upper() != "N/A":
            key = _local(c.tag)
            out[key] = v if key != "other" else f"{c.get('otherDesc', '')}: {v}"
    return out


def _dec(s: str) -> Decimal:
    return Decimal(s) if s and s.upper() not in {"N/A", "XXXX"} else Decimal(0)


def parse(xml: bytes, url: str) -> Holdings:
    root = ET.fromstring(xml)
    gen = next(e for e in root.iter() if _local(e.tag) == "genInfo")
    h = Holdings(_text(gen, "seriesId"), _text(gen, "seriesName"), _text(gen, "repPdDate"))
    for inv in (e for e in root.iter() if _local(e.tag) == "invstOrSec"):
        base = {"name": _text(inv, "name"), "title": _text(inv, "title"), "ids": _ids(inv),
                "balance": _dec(_text(inv, "balance")), "units": _text(inv, "units"),
                "currency": _text(inv, "curCd"), "value_usd": _dec(_text(inv, "valUSD")),
                "asset_cat": _text(inv, "assetCat"), "issuer_cat": _text(inv, "issuerCat"),
                "source_url": url}
        opt = next((e for e in inv.iter() if _local(e.tag) == "optionSwaptionWarrantDeriv"), None)
        debt = _child(inv, "debtSec")
        if opt is not None:
            ref = _child(opt, "descRefInstrmnt")
            kinds = [_local(c.tag) for c in ref] if ref is not None else []
            other = _child(ref, "otherRefInst") if ref is not None else None
            h.options.append({**base, "deriv_cat": opt.get("derivCat", ""),
                              "right": _text(opt, "putOrCall").lower(),
                              "position": _text(opt, "writtenOrPur").lower(),
                              "shares_per_contract": _dec(_text(opt, "shareNo")),
                              "strike": _dec(_text(opt, "exercisePrice")),
                              "strike_currency": _text(opt, "exercisePriceCurCd"),
                              "expiry": _text(opt, "expDt"),
                              "ref_kind": kinds[0] if kinds else "",
                              "ref_name": _text(other, "issuerName"), "ref_title": _text(other, "issueTitle"),
                              "ref_ids": _ids(other) if other is not None else {},
                              "ref_text": ET.tostring(ref, encoding="unicode") if ref is not None else ""})
        elif debt is not None and base["issuer_cat"] == "UST":
            h.treasuries.append({**base, "maturity": _text(debt, "maturityDt"),
                                 "coupon_kind": _text(debt, "couponKind"),
                                 "coupon_pct": _dec(_text(debt, "annualizedRt"))})
        elif base["units"] == "NS" and base["asset_cat"] == "EC":
            h.stocks.append(base)
    return h
