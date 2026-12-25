"""Turn a fund, a date and a selection into extract rows.

`extract(inputs, get)` is the one pipeline. `fetch` runs it with a `get` that downloads and records
each response; `build_extract` runs it with a `get` that reads the recorded snapshot, so a build
reads exactly the bytes the fetch saved and never touches the network.

Rules:
- FLEX options are left out: the filing says FLEX, or the strike is not a multiple of $0.50.
- Every other kept option is on a listed stock or ETF and is marked American. An option on anything
  else, or with an expiry that is neither a Friday (a Thursday before a Friday holiday) nor a
  month's last weekday, fails the build.
- A stock price is value / shares of a share row (units NS) in a fund's N-PORT, rounded half-up to
  the cent: the book's own fund, else a `price_from` fund's filing for the same date.
- A Saturday or Sunday book date is priced at the Friday close, with a note.
- CUSIPs, ISINs and other identifiers never reach a row.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from importlib import resources
from pathlib import Path

import jsonschema

from . import dividends, identifiers, nport, treasury
from .http import Response
from .snapshot import Snapshot, canonical_json

SCHEMA_VERSION = 1
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
CENT = Decimal("0.01")
HALF = Decimal("0.5")
SUFFIXES = {"INC", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "PLC", "LLC", "LP", "SA", "NV", "AG",
            "THE", "HOLDINGS"}

MARKET = resources.files("valuation_bench").joinpath("data", "market")

Get = Callable[[str], Response]


class BuildError(Exception):
    pass


@dataclass(frozen=True)
class Selector:
    kind: str = "option"
    underlying: str | None = None
    right: str | None = None
    expiry: str | None = None
    strike: Decimal | None = None
    maturity: str | None = None

    @classmethod
    def parse(cls, text: str) -> Selector:
        kw: dict = {}
        for part in filter(None, (p.strip() for p in text.split(","))):
            key, sep, val = part.partition("=")
            if not sep or key not in cls.__dataclass_fields__:
                raise ValueError(f"bad selector part {part!r} in {text!r}")
            kw[key] = Decimal(val) if key == "strike" else val.lower() if key in ("kind", "right") else val
        sel = cls(**kw)
        if sel.kind not in ("option", "treasury"):
            raise ValueError(f"selector kind must be option or treasury: {text!r}")
        return sel

    def matches(self, h: dict, kind: str) -> bool:
        if kind != self.kind:
            return False
        if kind == "treasury":
            return self.maturity is None or h["maturity"].startswith(self.maturity)
        names = " ".join([h["ref_name"], h["ref_title"], h["ref_ids"].get("ticker", "")]).lower()
        return ((self.underlying is None or self.underlying.lower() in names)
                and (self.right is None or h["right"] == self.right)
                and (self.expiry is None or h["expiry"].startswith(self.expiry))
                and (self.strike is None or h["strike"] == self.strike))


def pricing_date(as_of: date) -> tuple[date, str | None]:
    if as_of.weekday() < 5:
        return as_of, None
    friday = as_of - timedelta(days=as_of.weekday() - 4)
    day = as_of.strftime("%A")
    return friday, (f"{as_of.day} {as_of:%b %Y} is a {day}; priced at the Friday "
                    f"{friday.day} {friday:%b %Y} close.")


def stock_price(value: Decimal, shares: Decimal) -> Decimal:
    if shares <= 0:
        raise BuildError(f"cannot price a share row with {shares} shares")
    return (value / shares).quantize(CENT, rounding=ROUND_HALF_UP)


def fmt(d: Decimal, places: int = 2) -> str:
    """A fixed-point string with `places` decimals, or more where the source has more: it always
    holds a ".", so a quantity can never read as a CUSIP."""
    d = Decimal(d)
    q = d.quantize(Decimal(1).scaleb(-places))
    return f"{q:f}" if q == d else f"{d.normalize():f}"


def flex_reason(o: dict) -> str | None:
    text = " ".join([o["title"], o["name"], *o["ids"].values(), o["ref_text"]]).upper()
    if "FLEX" in text:
        return "the filing calls it FLEX"
    if o["strike"] % HALF:
        return f"strike {fmt(o['strike'])} is not a multiple of $0.50"
    return None


def check_listed(o: dict) -> None:
    exp = date.fromisoformat(o["expiry"])
    month_end = exp.month != (exp + timedelta(days=1 if exp.weekday() < 4 else 3)).month
    if not (exp.weekday() == 4 or exp.weekday() == 3 or (exp.weekday() < 5 and month_end)):
        raise BuildError(f"{o['title']}: expiry {o['expiry']} is not a listed expiry (a Friday, a Thursday "
                         "before a Friday holiday, or a month's last weekday)")
    if o["ref_kind"] != "otherRefInst":
        raise BuildError(f"{o['title']}: references {o['ref_kind'] or 'nothing'}, not a stock or ETF; "
                         "its exercise style is unknown")
    if o["deriv_cat"] != "OPT" or o["currency"] != "USD" or o["strike_currency"] not in ("USD", ""):
        raise BuildError(f"{o['title']}: not a USD stock option")


def norm(name: str) -> str:
    words = re.sub(r"[^A-Z0-9& ]", " ", name.upper()).split()
    while words and words[-1] in SUFFIXES:
        words.pop()
    return " ".join(words)


def same_security(o: dict, s: dict) -> bool:
    """Identifiers are compared only within one filing: they are stand-ins numbered per filing
    (`nport.mask`). Across filings only names are compared."""
    for key in ("cusip", "isin"):
        if o["source_url"] == s["source_url"] and key in o["ref_ids"] and key in s["ids"]:
            return o["ref_ids"][key] == s["ids"][key]
    ref = {norm(o["ref_title"]), norm(o["ref_name"])} - {""}
    return bool(ref & ({norm(s["title"]), norm(s["name"])} - {""}))


def _json(get: Get, url: str):
    resp = get(url)
    if resp.status != 200:
        raise BuildError(f"{url}: status {resp.status}")
    return json.loads(resp.body)


def find_filing(get: Get, cik: str, series_id: str | None, as_of: date) -> nport.Filing:
    first = _json(get, nport.submissions_url(cik))
    found = nport.candidates([first], cik, as_of)
    for page in first["filings"].get("files", []):
        if found:
            break
        found = nport.candidates([_json(get, nport.submissions_page_url(page["name"]))], cik, as_of)
    if series_id:
        for f in found:
            resp = get(f.headers_url)
            if resp.status == 200 and series_id in nport.series_of(resp.body):
                return f
        raise nport.FilingNotFound(f"no {nport.FORM} for CIK {cik} series {series_id} with report date "
                                   f"{as_of.isoformat()} on EDGAR")
    if len(found) != 1:
        raise nport.FilingNotFound(f"{len(found)} {nport.FORM} filings for CIK {cik} with report date "
                                   f"{as_of.isoformat()}; pass a series id" if found else
                                   f"no {nport.FORM} for CIK {cik} with report date {as_of.isoformat()}")
    return found[0]


def load_holdings(get: Get, fund: dict, as_of: date) -> tuple[nport.Filing, nport.Holdings]:
    filing = find_filing(get, fund["cik"], fund.get("series_id"), as_of)
    resp = get(filing.xml_url)
    if resp.status != 200:
        raise BuildError(f"{filing.xml_url}: status {resp.status}")
    h = nport.parse(resp.body, filing.xml_url)
    if fund.get("series_id") and h.series_id != fund["series_id"]:
        raise BuildError(f"{filing.xml_url} is series {h.series_id}, not {fund['series_id']}")
    if h.report_date != as_of.isoformat():
        raise BuildError(f"{filing.xml_url} reports {h.report_date}, not {as_of.isoformat()}")
    return filing, h


def issuer_of(o: dict, tickers: dict) -> tuple[int, str]:
    """(CIK, ticker) of an option's underlying from SEC's company_tickers.json. Never guesses."""
    entries = list(tickers.values())
    want = o["ref_ids"].get("ticker")
    hits = ([e for e in entries if e["ticker"].upper() == want.upper()] if want else
            [e for e in entries if norm(e["title"]) in {norm(o["ref_title"]), norm(o["ref_name"])} - {""}])
    ciks = {e["cik_str"] for e in hits}
    if len(ciks) != 1:
        raise BuildError(f"{o['title']}: {'no' if not ciks else 'more than one'} SEC issuer matches "
                         f"{want or o['ref_title'] or o['ref_name']!r} in {TICKERS_URL}")
    return hits[0]["cik_str"], hits[0]["ticker"]


def extract(inputs: dict, get: Get) -> dict:
    fund, as_of = inputs["fund"], date.fromisoformat(inputs["as_of"])
    keep = [Selector.parse(s) for s in inputs["keep"]]
    priced_on, sat_note = pricing_date(as_of)
    filing, h = load_holdings(get, fund, as_of)
    notes = list(inputs.get("notes", []))
    if sat_note:
        notes.append(sat_note)

    flex, listed = [], []
    for o in h.options:
        reason = flex_reason(o)
        if reason:
            flex.append({"underlying": o["ref_title"] or o["ref_name"], "right": o["right"],
                         "strike": fmt(o["strike"]), "expiry": o["expiry"], "reason": reason})
        else:
            listed.append(o)
    notes.append(f"{len(flex)} FLEX option holding(s) left out; see flex_dropped.")

    picked: list[tuple[str, dict]] = []
    for sel in keep:
        pool = listed if sel.kind == "option" else h.treasuries
        hits = [x for x in pool if sel.matches(x, sel.kind)]
        if not hits:
            raise BuildError(f"selector {sel} matches no {'listed option' if sel.kind == 'option' else 'Treasury'} "
                             f"in {filing.xml_url}")
        picked += [(sel.kind, x) for x in hits if all(x is not y for _, y in picked)]
    options = [o for k, o in picked if k == "option"]
    for o in options:
        check_listed(o)

    # one share row per underlying: the fund's own, else a price_from fund's for the same date
    others: list[tuple[nport.Filing, nport.Holdings]] | None = None
    underlyings: list[tuple[dict, dict, nport.Filing, nport.Holdings]] = []
    for o in options:
        if any(same_security(o, s) for _, s, _, _ in underlyings):
            continue
        found = [(s, filing, h) for s in h.stocks if same_security(o, s)]
        if len(found) > 1:
            raise BuildError(f"{o['title']}: more than one share row matches its underlying")
        if not found:
            if others is None:
                others = [load_holdings(get, f, as_of) for f in inputs.get("price_from", [])]
            found = [(s, f, oh) for f, oh in others for s in oh.stocks if same_security(o, s)][:1]
        if not found:
            raise BuildError(f"{o['title']}: no share row for its underlying in the fund's N-PORT or a "
                             "price_from fund's; stock prices come only from fund share rows")
        s, f, oh = found[0]
        if f is not filing:
            notes.append(f"{h.series_name} holds no {s['title']} shares: its price is from "
                         f"{oh.series_name}'s N-PORT ({f.accession}) for the same date.")
        underlyings.append((o, s, f, oh))

    tickers = _json(get, TICKERS_URL) if underlyings else {}
    rows: list[dict] = []
    for o in options:
        _, ticker = issuer_of(o, tickers)
        rows.append({"kind": "option", "title": o["title"], "underlying": o["ref_title"] or o["ref_name"],
                     "ticker": ticker, "right": o["right"], "strike": fmt(o["strike"]), "expiry": o["expiry"],
                     "exercise_style": "American", "position": o["position"], "contracts": fmt(o["balance"]),
                     "shares_per_contract": fmt(o["shares_per_contract"]), "value_usd": fmt(o["value_usd"]),
                     "accession": filing.accession, "source_url": o["source_url"]})
    div_rows: list[dict] = []
    for o, s, f, oh in underlyings:
        cik, ticker = issuer_of(o, tickers)
        rows.append({"kind": "stock", "issuer": s["title"], "ticker": ticker, "held_by": oh.series_name,
                     "shares": fmt(s["balance"]), "value_usd": fmt(s["value_usd"]),
                     "price": fmt(stock_price(s["value_usd"], s["balance"])),
                     "accession": f.accession, "source_url": s["source_url"]})
        until = max(date.fromisoformat(x["expiry"]) for x in options if same_security(x, s))
        if s["issuer_cat"] == "RF":
            subs = _json(get, nport.submissions_url(str(cik)))
            rep = dividends.annual_report(subs, priced_on)
            url = dividends.annual_report_url(cik, rep)
            resp = get(url)
            if resp.status != 200:
                raise BuildError(f"{url}: status {resp.status}")
            div_rows += dividends.fund_rows(s["title"], ticker, cik, rep,
                                            dividends.fund_distributions(resp.body), priced_on, until)
        else:
            got, note = dividends.company_rows(s["title"], ticker, cik, get(dividends.concept_url(cik)),
                                               priced_on, until)
            div_rows += got
            if note:
                notes.append(note)
    for kind, t in picked:
        if kind == "treasury":
            rows.append({"kind": "treasury", "title": t["title"], "coupon_kind": t["coupon_kind"],
                         "coupon_pct": fmt(t["coupon_pct"], 3), "maturity": t["maturity"],
                         "face_usd": fmt(t["balance"]), "value_usd": fmt(t["value_usd"]),
                         "accession": filing.accession, "source_url": t["source_url"]})
    csv_url = treasury.csv_url(priced_on.year)
    resp = get(csv_url)
    if resp.status != 200:
        raise BuildError(f"{csv_url}: status {resp.status}")
    rows += [{**r, "par_yield_pct": fmt(r["par_yield_pct"])} for r in treasury.parse(resp.body, priced_on, csv_url)]
    rows += [{**r, "amount_per_share": fmt(r["amount_per_share"], 4)} for r in div_rows]
    if div_rows:
        notes.append("Dividend rows are projections (scenario: true): no filing used gives a future ex-date.")

    out = {"schema_version": SCHEMA_VERSION,
           "fund": {"cik": str(int(fund["cik"])), "series_id": h.series_id, "name": h.series_name},
           "as_of": as_of.isoformat(), "priced_on": priced_on.isoformat(),
           "filing": {"form": nport.FORM, "accession": filing.accession, "filed": filing.filed,
                      "source_url": filing.xml_url},
           "selection": list(inputs["keep"]), "price_from": list(inputs.get("price_from", [])),
           "notes": notes, "flex_dropped": flex, "rows": rows}
    hits = identifiers.find(out)
    if hits:
        raise BuildError(f"identifier-shaped values in the extract: {hits}")
    validate(out)
    return out


def schema() -> dict:
    return json.loads(MARKET.joinpath("market_data.schema.json").read_text())


def validate(extract_: dict) -> None:
    jsonschema.validate(extract_, schema())


def build_extract(snapshot: Path) -> dict:
    snap = Snapshot(snapshot)
    if not snap.inputs:
        raise BuildError(f"{snapshot} has no manifest.json; run fetch first")
    return extract(snap.inputs, snap.response)


def dumps(extract_: dict) -> bytes:
    return canonical_json(extract_)
