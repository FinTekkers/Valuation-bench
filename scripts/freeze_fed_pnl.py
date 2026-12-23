"""One-off: fetch the Fed P&L analyst task's public data and freeze it, with its two comparison fixtures.

    .venv/bin/python scripts/freeze_fed_pnl.py --cache /tmp/fed-pnl-raw

Writes src/valuation_bench/data/fed_pnl/ (the raw files, as published) and
tests/fixtures/fed_pnl_soma_pnl.json and tests/fixtures/fed_pnl_audited.json. Nothing imports this
script: the template and its tests read only the frozen files, so they never call a live service.
Every download is cached in --cache, so a rerun fetches only what is missing. The /free/soma-pnl
capture is one read-only GET of the public page's data; nothing is written to any ledger.

Sources:
- NY Fed Markets API /api/soma/tsy/get/asof/<date>.json: every weekly as-of date from 1 Dec 2010 to
  7 Jan 2026 (one reply per line, as served).
- NY Fed Markets API /api/tsy/all/results/details/search.json: Treasury outright operation results,
  one reply per calendar year 2010-2025 (one reply per line, as served).
- FiscalData auctions_query: every auction row of each security held or traded in 2010-2025, and every
  auction issued from December 2010 to January 2026 with SOMA add-ons (rows unchanged).
- TreasuryDirect FedInvest securityprice.csv (CSV FORMAT download) for the last SOMA as-of date of each
  month from December 2010 to December 2025 that has prices, for 31 December 2010-2025 (or the last
  business day before it), and for the date of each operation the NY Fed published without a price.
- BLS Public Data API v2, series CUUR0000SA0 (CPI-U, not seasonally adjusted), 2009-2018 and 2019-2026.
- fintekkers.org/free/soma-pnl (its SvelteKit __data.json): the yearly totals the page shows.
- The Federal Reserve Banks' audited combined financial statements, 2011-2025: the three lines in
  AUDITED below, each checked against its PDF page with pdftotext when it is installed.
"""
from __future__ import annotations

import argparse
import gzip
import http.cookiejar
import json
import lzma
import re
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "src" / "valuation_bench" / "data" / "fed_pnl"
FIXTURES = ROOT / "tests" / "fixtures"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) valuation-bench-freeze"}
NYFED = "https://markets.newyorkfed.org/api"
FISCAL = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/auctions_query"
FEDINVEST = "https://www.treasurydirect.gov/GA-FI/FedInvest/selectSecurityPriceDate"
BLS = "https://api.bls.gov/publicAPI/v2/timeseries/data/CUUR0000SA0?startyear={a}&endyear={b}"
SOMA_PNL = "https://www.fintekkers.org/free/soma-pnl/__data.json"
FIRST, LAST = date(2010, 12, 1), date(2026, 1, 7)
NA_PRICES_FROM = date(2010, 11, 12)  # NY Fed operation results carry prices from this date
YEARS = range(2010, 2026)
TIMEOUT = 300

# Audited combined financial statements: year -> line -> (value in $ millions, [(statements year, PDF page,
# text on that page)], how the value follows from the text). A year's total adds up exactly these three
# Treasury lines, on amortised cost: interest income (net of premium amortisation, with TIPS inflation
# compensation), realised gains and the change in cumulative unrealised gains (fair value less amortised
# cost). They include FRNs. 2011 and 2012 have no change table: the change is fair value less amortised
# cost at the year end less the same a year earlier. A dash in a table is zero.
FED = "https://www.federalreserve.gov"
PDF = {**{y: f"{FED}/monetarypolicy/files/BSTcombinedfinstmt{y}.pdf" for y in range(2011, 2015)},
       **{y: f"{FED}/aboutthefed/files/combinedfinstmt{y}.pdf" for y in range(2015, 2026)}}
INCOME = {2011: (2011, 7, "Treasury securities, net 42,257"), 2012: (2013, 7, "Treasury securities, net 51,591 46,416"),
          2013: (2013, 7, "Treasury securities, net 51,591 46,416"), 2014: (2014, 7, "63,011"),
          2015: (2015, 6, "Treasury securities, net 63,317 63,011"), 2016: (2016, 6, "Treasury securities, net 63,845 63,317"),
          2017: (2017, 6, "Treasury securities, net 64,267 63,845"), 2018: (2018, 6, "Treasury securities, net 62,807 64,267"),
          2019: (2019, 6, "Treasury securities, net 58,532 62,807"), 2020: (2020, 6, "Treasury securities, net 67,539 58,532"),
          2021: (2021, 6, "Treasury securities, net 92,610 67,539"), 2022: (2022, 7, "Treasury securities, net 115,872 92,610"),
          2023: (2023, 7, "Treasury securities, net 106,479 115,872"),
          2024: (2024, 7, "Treasury securities, net 100,518 106,479"),
          2025: (2025, 7, "Treasury securities, net 106,560 100,518")}
CHANGES = {2013: (2014, 30, "Treasury securities - 158,150 - (183,225)"),
           2014: (2014, 30, "Treasury securities - 158,150 - (183,225)"),
           2015: (2015, 31, "Treasury securities $ - $ (44,819) $ - $ 158,150"),
           2016: (2016, 30, "Treasury securities $ (15) $ (21,949) $ - $ (44,819)"),
           2017: (2017, 30, "Treasury securities $ 28 $ 13,991 $ (15) $ (21,949)"),
           2018: (2018, 30, "Treasury securities $ 5 $ (51,743) $ 28 $ 13,991"),
           2019: (2019, 30, "Treasury securities $ - $ 103,594 $ 5 $ (51,743)"),
           2020: (2020, 37, "Treasury securities $ 2 $ 159,559 $ - $ 103,594"),
           2021: (2021, 37, "Treasury securities $ - $ (164,056) $ 2 $ 159,559"),
           2022: (2022, 43, "Treasury securities $ (5) $ (807,471) $ — $ (164,056)"),
           2023: (2023, 42, "Treasury securities $ (32) $ 87,598 $ (5) $ (807,471)"),
           2024: (2024, 41, "Treasury securities $ (37) $ (67,919) $ (32) $ 87,598"),
           2025: (2025, 41, "Treasury securities $ (42) $ 117,902 $ (37) $ (67,919)")}
VALUES = {  # interest income, realised gains, change in unrealised gains
    2011: (42257, 2258, 120339), 2012: (46416, 13255, -1142), 2013: (51591, 0, -183225), 2014: (63011, 0, 158150),
    2015: (63317, 0, -44819), 2016: (63845, -15, -21949), 2017: (64267, 28, 13991), 2018: (62807, 5, -51743),
    2019: (58532, 0, 103594), 2020: (67539, 2, 159559), 2021: (92610, 0, -164056), 2022: (115872, -5, -807471),
    2023: (106479, -32, 87598), 2024: (100518, -37, -67919), 2025: (106560, -42, 117902)}
EARLY = {  # 2011 and 2012: no change table
    2011: {"treasury_gains_net": ([(2011, 7, "Treasury securities gains, net 2,258")], "as stated"),
           "unrealized_change": ([(2011, 30, "Total Treasury securities 1,663,446 88,153 (1,322) 1,750,277 1,916,546"),
                                  (2011, 30, "Total Treasury securities 1,021,493 46,795 (1,336) 1,066,952 1,112,882")],
                                 ("(1,916,546 - 1,750,277) - (1,112,882 - 1,066,952): fair value less amortized "
                                 "cost at 31 Dec 2011 less the same at 31 Dec 2010"))},
    2012: {"treasury_gains_net": ([(2013, 7, "Treasury securities gains, net - 13,255")], "2012 column"),
           "unrealized_change": ([(2012, 34, "1,974,315"), (2012, 34, "1,916,546"), (2012, 30, "1,809,188"),
                                  (2011, 30, "1,750,277")],
                                 ("(1,974,315 - 1,809,188) - (1,916,546 - 1,750,277): Treasury fair value (Level 2 "
                                 "table) less amortized cost (balance at 31 Dec) for 2012, less the same for 2011"))},
}


def audited() -> dict:
    out = {}
    for y, (inc, gains, unreal) in VALUES.items():
        rows = {"interest_income_treasury": (inc, [INCOME[y]], f"{y} column")}
        if y in EARLY:
            for k, (texts, how) in EARLY[y].items():
                rows[k] = ({"treasury_gains_net": gains, "unrealized_change": unreal}[k], texts, how)
        else:
            rows["treasury_gains_net"] = (gains, [CHANGES[y]], f"{y} realized gains (losses), net column")
            rows["unrealized_change"] = (unreal, [CHANGES[y]], (f"{y} change in cumulative unrealized gains "
                                                                "(losses) column"))
        out[y] = rows
    return out


AUDITED_LINES = {
    "interest_income_treasury": "Combined Statements of Operations, Interest income: System Open Market Account: "
                                "Treasury securities, net",
    "treasury_gains_net": "Other items of income (loss): System Open Market Account: Treasury securities gains "
                          "(losses), net (the realized gains in the SOMA note's change table)",
    "unrealized_change": "SOMA note: change in cumulative unrealized gains (losses) on Treasury securities "
                         "(fair value less amortized cost)",
}


# ------------------------------------------------------------------ fetching, cached

def get(url: str, cache: Path) -> bytes:
    """`url`'s body, kept in `cache` (a cached copy is never fetched again)."""
    if cache.exists():
        return cache.read_bytes()
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                body = r.read()
            break
        except OSError as exc:
            if attempt == 4:
                raise RuntimeError(f"{url}: {exc}") from exc
            time.sleep(5 * (attempt + 1))
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_suffix(cache.suffix + ".part")
    tmp.write_bytes(body)
    tmp.rename(cache)
    time.sleep(0.3)
    return body


def fedinvest(day: date, cache: Path) -> bytes | None:
    """FedInvest's CSV for `day`, or None when it published no prices."""
    if cache.exists():
        return cache.read_bytes()
    miss = cache.with_suffix(".none")
    if miss.exists():
        return None
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = list(UA.items())
    page = op.open(FEDINVEST, timeout=TIMEOUT).read().decode()
    csrf = re.search(r'name="_csrf" value="([^"]+)"', page).group(1)
    body = urllib.parse.urlencode({"priceDate": day.isoformat(), "submit": "Show Prices", "_csrf": csrf}).encode()
    res = op.open(FEDINVEST, body, timeout=TIMEOUT).read().decode()
    m = re.search(r'<form[^>]*action="([^"]*securityPriceDetail[^"]*)"(.*?)</form>', res, re.DOTALL)
    csv = None
    if m:
        fields = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', m.group(2)))
        fields.update({"fileType": "csv", "csv": "CSV FORMAT"})
        csv = op.open(urllib.parse.urljoin(FEDINVEST, m.group(1)), urllib.parse.urlencode(fields).encode(),
                      timeout=TIMEOUT).read()
    cache.parent.mkdir(parents=True, exist_ok=True)
    if not csv or len(csv) < 1000:
        miss.touch()
        return None
    cache.write_bytes(csv)
    time.sleep(1)
    return csv


def one_line(raw: bytes) -> bytes:
    """A reply as one JSON Lines line: unchanged unless it holds a newline."""
    raw = raw.strip()
    return raw if b"\n" not in raw else json.dumps(json.loads(raw), separators=(",", ":")).encode()


# ------------------------------------------------------------------ the frozen data

def freeze_holdings(cache: Path) -> list[str]:
    asof = json.loads(get(f"{NYFED}/soma/asofdates/list.json", cache / "asof.json"))["soma"]["asOfDates"]
    days = sorted(d for d in asof if FIRST.isoformat() <= d <= LAST.isoformat())
    lines = [one_line(get(f"{NYFED}/soma/tsy/get/asof/{d}.json", cache / "soma" / f"{d}.json")) for d in days]
    (DATA / "soma_tsy_weekly_2010_2025.jsonl.xz").write_bytes(lzma.compress(b"\n".join(lines) + b"\n", preset=9))
    return days


def freeze_operations(cache: Path) -> list[dict]:
    lines, ops = [], []
    for y in YEARS:
        url = f"{NYFED}/tsy/all/results/details/search.json?startDate={y}-01-01&endDate={y}-12-31"
        raw = get(url, cache / "ops" / f"{y}.json")
        lines.append(one_line(raw))
        ops += json.loads(raw).get("treasury", {}).get("auctions", [])
    (DATA / "nyfed_tsy_operations_2010_2025.jsonl.xz").write_bytes(lzma.compress(b"\n".join(lines) + b"\n", preset=9))
    return ops


def freeze_auctions(cache: Path, ops: list[dict]) -> None:
    p = cache / "auctions_all.json"
    if not p.exists():
        rows, page = [], 1
        while True:
            url = f"{FISCAL}?page%5Bsize%5D=5000&page%5Bnumber%5D={page}&sort=auction_date,cusip"
            d = json.loads(get(url, cache / "auctions" / f"page{page}.json"))
            rows += d["data"]
            if page >= d["meta"]["total-pages"]:
                break
            page += 1
        p.write_text(json.dumps({"data": rows, "meta": {"labels": d["meta"]["labels"]}}))
    allrows = json.loads(p.read_text())
    held = set()
    for line in lzma.decompress((DATA / "soma_tsy_weekly_2010_2025.jsonl.xz").read_bytes()).splitlines():
        held |= {r["cusip"] for r in json.loads(line)["soma"]["holdings"]}
    held |= {x["cusip"] for o in ops for x in o["details"]}
    keep = [r for r in allrows["data"] if r["cusip"] in held or (
        FIRST.isoformat() <= r["issue_date"] <= LAST.isoformat() and r["soma_accepted"] not in ("null", "0"))]
    out = {"data": keep, "meta": {"labels": allrows["meta"]["labels"],
                                  "source": f"{FISCAL} (all pages; rows of the securities SOMA held or traded "
                                            "in 2010-2025, and of every auction issued in that span with SOMA "
                                            "add-ons), unchanged"}}
    (DATA / "fiscaldata_auctions_query.json.xz").write_bytes(lzma.compress(json.dumps(out).encode(), preset=9))


def freeze_fedinvest(cache: Path, days: list[str], ops: list[dict]) -> None:
    by_month: dict[str, list[str]] = {}
    for d in days:
        if d <= "2025-12-31":
            by_month.setdefault(d[:7], []).append(d)
    want = []
    for month, ds in sorted(by_month.items()):  # the month's last as-of date that has prices
        for d in sorted(ds, reverse=True):
            if fedinvest(date.fromisoformat(d), cache / "fi" / f"fedinvest_{d}.csv"):
                want.append(d)
                break
    for o in ops:  # an operation published without a price for a security it traded: its day's prices
        d = date.fromisoformat(o["operationDate"])
        if d >= NA_PRICES_FROM and any(float(x.get("parAmountAccepted") or 0) > 0 and x.get("weightedAvgAccptPrice")
                                       in (None, "", "NA") for x in o["details"]):
            fedinvest(d, cache / "fi" / f"fedinvest_{d.isoformat()}.csv")
            want.append(d.isoformat())
    for y in YEARS:  # 31 December, or the last day before it with prices
        d = date(y, 12, 31)
        while d.weekday() >= 5 or not fedinvest(d, cache / "fi" / f"fedinvest_{d.isoformat()}.csv"):
            d -= timedelta(1)
        want.append(d.isoformat())
    for d in sorted(set(want)):
        src = cache / "fi" / f"fedinvest_{d}.csv"
        (DATA / f"fedinvest_{d}.csv.gz").write_bytes(gzip.compress(src.read_bytes(), 9, mtime=0))


def freeze_cpi(cache: Path) -> None:
    for a, b in ((2009, 2018), (2019, 2026)):
        raw = get(BLS.format(a=a, b=b), cache / f"bls_{a}_{b}.json")
        if json.loads(raw)["status"] != "REQUEST_SUCCEEDED":
            raise RuntimeError(f"BLS {a}-{b}: {raw[:200]!r}")
        (DATA / f"bls_api_CUUR0000SA0_{a}_{b}.json").write_bytes(raw)


# ------------------------------------------------------------------ the fixtures (tests only)

def devalue(chunk: dict):
    arr = chunk["data"]

    def h(i):
        if i == -1:
            return None
        v = arr[i]
        if isinstance(v, dict):
            return {k: h(x) for k, x in v.items()}
        if isinstance(v, list):
            return [h(x) for x in v]
        return v
    return h(0)


def freeze_soma_pnl(cache: Path) -> None:
    raw = get(SOMA_PNL, cache / "soma_pnl__data.json").decode()
    chunk = next(json.loads(ln) for ln in raw.splitlines()[1:] if '"type":"chunk"' in ln)
    pnl = devalue(chunk)
    parts = ("COUPON_INCOME", "MATURITY_PROFIT_LOSS", "REALIZED_PROFIT_LOSS", "PROFIT_LOSS")
    cum = {}
    for d in pnl["dates"]:
        if not d["ok"]:
            raise RuntimeError(f"/free/soma-pnl {d['asOf']}: not ok")
        rows = [r for r in d["rows"] if r["productType"] not in ("CURRENCY", "TREASURY_FRN")]
        cum[d["asOf"]] = sum(r["measures"].get(k) or 0.0 for r in rows for k in parts)
    totals = {str(y): round(cum[f"{y}-12-31"] - cum[f"{y - 1}-12-31"], 2) for y in range(2011, 2026)}
    out = {"source": "https://www.fintekkers.org/free/soma-pnl (its __data.json), captured "
                     f"{date.today().isoformat()}: FinTekkers ledger-service Position/Search on the 'Federal "
                     "Reserve SOMA Holdings' portfolio as of 31 December 2010-2025",
           "scope": "Treasury bills, notes, bonds and TIPS; FRNs, agency MBS and cash left out, as the page does. "
                    "Each year's total only: the change in the sum of COUPON_INCOME, MATURITY_PROFIT_LOSS, "
                    "REALIZED_PROFIT_LOSS and PROFIT_LOSS from one 31 December to the next. The ledger keeps "
                    "FIFO lots, so its parts are not comparable with a weighted-average split; only totals are.",
           "unit": "USD", "totals": totals}
    (FIXTURES / "fed_pnl_soma_pnl.json").write_text(json.dumps(out, indent=1) + "\n")


def page_text(cache: Path, doc: int, page: int) -> str:
    pdf = cache / "audit" / f"combinedfinstmt{doc}.pdf"
    get(PDF[doc], pdf)
    text = subprocess.run(["pdftotext", "-layout", "-f", str(page), "-l", str(page), str(pdf), "-"],
                          capture_output=True, text=True, timeout=120, check=True).stdout
    return re.sub(r"\s+", " ", text)


def freeze_audited(cache: Path) -> None:
    check = shutil.which("pdftotext") is not None
    if not check:
        print("pdftotext not installed: the audited pages are not checked")
    years = {}
    for y, rows in audited().items():
        years[str(y)] = {}
        for k, (value, texts, how) in rows.items():
            for doc, page, text in texts:
                if check and text not in page_text(cache, doc, page):
                    raise RuntimeError(f"{y} {k}: {text!r} is not on page {page} of {PDF[doc]}")
            years[str(y)][k] = {"value": value * 1_000_000, "how": how,
                                "sources": [{"pdf": PDF[doc], "page": page, "text": text} for doc, page, text in texts]}
    out = {"source": "Federal Reserve Banks, Combined Financial Statements (audited), 2011-2025",
           "lines": AUDITED_LINES,
           "basis": "amortised cost; Treasury securities including FRNs. A year's total is the sum of its three "
                    "lines: on any cost basis interest plus realised plus the change in unrealised gains is the "
                    "same total.",
           "unit": "USD", "years": years}
    (FIXTURES / "fed_pnl_audited.json").write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--cache", type=Path, required=True, help="where raw downloads are kept between runs")
    a = p.parse_args(argv)
    DATA.mkdir(parents=True, exist_ok=True)
    days = freeze_holdings(a.cache)
    ops = freeze_operations(a.cache)
    freeze_auctions(a.cache, ops)
    freeze_fedinvest(a.cache, days, ops)
    freeze_cpi(a.cache)
    freeze_soma_pnl(a.cache)
    freeze_audited(a.cache)
    print(f"froze {len(days)} weeks into {DATA}")


if __name__ == "__main__":
    main()
