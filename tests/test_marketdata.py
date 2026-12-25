"""Frozen market data (VB-17): the practice extracts, their recorded source responses and the
fetch/build pipeline. Every test is offline: recorded snapshots or a synthetic in-memory world."""
from __future__ import annotations

import gzip
import json
import os
import socket
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from importlib import resources
from pathlib import Path
from urllib.parse import urlsplit

import jsonschema
import pytest

from valuation_bench import cli
from valuation_bench.marketdata import build, http, identifiers, nport, sources, treasury
from valuation_bench.marketdata.dividends import concept_url
from valuation_bench.marketdata.http import Client, HostNotAllowed, Response
from valuation_bench.marketdata.snapshot import ReplayTransport, Snapshot

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "marketdata"
MARKET = resources.files("valuation_bench").joinpath("data", "market")
UA = "FinTekkers research admin@fintekkers.org"
NS = "{http://www.sec.gov/edgar/nport}"

# The practice books this public repo may hold (guardrail 4): nothing scored, ever.
PRACTICE = {"camelot-2025-09-30": ("1281790", "S000061828", "2025-09-30"),
            "camelot-2025-12-31": ("1281790", "S000061828", "2025-12-31"),
            "zega-2026-10-31": ("1742912", "S000072366", "2026-10-31")}
PRACTICE_PRICE_FROM = {"835663"}  # Glenmede Secured Options Portfolio: SPY share row for 31 Oct 2026
NOT_EXTRACTS = {"market_data.schema.json", "terms.json"}


def extracts() -> dict[str, dict]:
    return {p.name.removesuffix(".json"): json.loads(p.read_text()) for p in MARKET.iterdir()
            if p.name.endswith(".json") and p.name not in NOT_EXTRACTS}


def terms() -> dict:
    return json.loads(MARKET.joinpath("terms.json").read_text())


def urls_in(obj) -> list[str]:
    if isinstance(obj, dict):
        return [u for v in obj.values() for u in urls_in(v)]
    if isinstance(obj, list):
        return [u for v in obj for u in urls_in(v)]
    return [obj] if isinstance(obj, str) and obj.startswith("https://") else []


def raw(book: str, url: str) -> bytes:
    return Snapshot(FIXTURES / book / "snapshot").read(url)


# ---- a synthetic world: a made-up fund, used to prove inputs matter and to drive error paths ----

SYN_CIK, SYN_SERIES, SYN_DATE = "9999901", "S000000901", date(2024, 3, 28)


def syn_option(title, right, strike, expiry, ref="Example Widgets Inc", ids="", ref_ids=""):
    return (f"<invstOrSec><name>Options Clearing Corp.</name><title>{title}</title><cusip>N/A</cusip>{ids}"
            f"<balance>10</balance><units>NC</units><curCd>USD</curCd><valUSD>1234.5</valUSD>"
            f"<assetCat>DE</assetCat><issuerCat>CORP</issuerCat><derivativeInfo>"
            f"<optionSwaptionWarrantDeriv derivCat=\"OPT\"><putOrCall>{right}</putOrCall>"
            f"<writtenOrPur>Purchased</writtenOrPur><descRefInstrmnt><otherRefInst><issuerName>{ref}</issuerName>"
            f"<issueTitle>{ref}</issueTitle>{ref_ids}</otherRefInst></descRefInstrmnt><shareNo>100</shareNo>"
            f"<exercisePrice>{strike}</exercisePrice><exercisePriceCurCd>USD</exercisePriceCurCd>"
            f"<expDt>{expiry}</expDt></optionSwaptionWarrantDeriv></derivativeInfo></invstOrSec>")


def syn_world(as_of=SYN_DATE, options=None, rates_on=None, cik=SYN_CIK, series=SYN_SERIES, stock_ids="",
              extra="") -> dict[str, Response]:
    accn = f"{int(cik):010d}-24-000001"
    filing = nport.Filing(cik, accn, as_of.isoformat(), "2024-05-20")
    opts = options if options is not None else [syn_option("Example Widgets Inc, June 21, 2024, Call @ $20",
                                                           "Call", "20", "2024-06-21")]
    xml = (f'<edgarSubmission xmlns="http://www.sec.gov/edgar/nport"><formData><genInfo>'
           f"<seriesName>Synthetic Practice Fund</seriesName><seriesId>{series}</seriesId>"
           f"<repPdDate>{as_of.isoformat()}</repPdDate></genInfo><invstOrSecs>"
           "<invstOrSec><name>Example Widgets Inc</name><title>Example Widgets Inc</title>"
           + (stock_ids or "<cusip>N/A</cusip>") +
           "<balance>300.00</balance><units>NS</units><curCd>USD</curCd><valUSD>6543.21</valUSD>"
           "<assetCat>EC</assetCat><issuerCat>CORP</issuerCat></invstOrSec>"
           + "".join(opts) + extra + "</invstOrSecs></formData></edgarSubmission>")
    day = rates_on or as_of
    csv = f'Date,"1 Mo","10 Yr"\n{day:%m/%d/%Y},5.49,4.20\n'
    subs = {"name": "Synthetic Practice Trust", "filings": {"files": [], "recent": {
        "form": ["NPORT-P"], "accessionNumber": [accn], "reportDate": [as_of.isoformat()],
        "filingDate": ["2024-05-20"], "primaryDocument": ["primary_doc.xml"]}}}
    def ok(body):
        return Response(200, {"Content-Type": "application/octet-stream"}, body)

    return {nport.submissions_url(cik): ok(json.dumps(subs).encode()),
            filing.headers_url: ok(f"<SERIES-ID>{series}\n".encode()),
            filing.xml_url: ok(xml.encode()),
            build.TICKERS_URL: ok(json.dumps({"0": {"cik_str": 9999902, "ticker": "WIDG",
                                                    "title": "EXAMPLE WIDGETS INC"}}).encode()),
            concept_url(9999902): Response(404, {}, b"{}"),
            treasury.csv_url(as_of.year): ok(csv.encode())}


class FakeTransport:
    def __init__(self, world: dict[str, Response], fail_first: int = 0, clock=None):
        self.world, self.calls, self.fail_first, self.clock, self.times = world, [], fail_first, clock, []

    def __call__(self, url, headers):
        self.calls.append((url, dict(headers)))
        if self.clock:
            self.times.append(self.clock())
        if sum(u == url for u, _ in self.calls) <= self.fail_first:
            return Response(503, {}, b"")
        return self.world[url]


def syn_extract(**kw) -> dict:
    world = syn_world(**kw)
    inputs = sources.inputs(sources.Fund(SYN_CIK, SYN_SERIES), kw.get("as_of", SYN_DATE),
                            {"keep": ["underlying=Widgets"]})
    return build.extract(inputs, lambda url: world[url])


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


# ---- metric 1: every row cites sec.gov / home.treasury.gov or is a scenario; terms cover hosts ----

def test_extracts_load_validate_and_cite_known_hosts():
    got = extracts()
    assert set(got) == set(PRACTICE)
    schema, hosts = build.schema(), terms()
    for name, ex in got.items():
        jsonschema.validate(ex, schema)
        assert ex == json.loads(MARKET.joinpath(f"{name}.json").read_text())  # same numbers every load
        assert ex["rows"], name
        for row in ex["rows"]:
            assert row.get("scenario") is True or urlsplit(row["source_url"]).hostname in hosts, row
            if row.get("scenario"):
                assert row["note"]
        for url in urls_in(ex):
            host = urlsplit(url).hostname
            assert host in hosts and host in http.ALLOWED_HOSTS, url
            assert host.endswith("sec.gov") or host == "home.treasury.gov", url
    for entry in hosts.values():
        assert {"publisher", "status", "attribution", "fair_access", "terms_url"} <= set(entry)


def test_schema_rejects_uncited_rows():
    schema = build.schema()
    base = json.loads(MARKET.joinpath("camelot-2025-09-30.json").read_text())
    rate = next(r for r in base["rows"] if r["kind"] == "rate")

    def check(row):
        jsonschema.validate({**base, "rows": [row]}, schema)

    uncited = {k: v for k, v in rate.items() if k != "source_url"}
    with pytest.raises(jsonschema.ValidationError):
        check(uncited)
    with pytest.raises(jsonschema.ValidationError):
        check({**uncited, "scenario": True})
    with pytest.raises(jsonschema.ValidationError):
        check({**rate, "source_url": "https://fred.stlouisfed.org/series/DGS10"})
    check({**uncited, "scenario": True, "note": "a +100bp move with no filing behind it"})


# ---- metric 2: no CUSIP or ISIN in any extract ----

def test_extracts_hold_no_cusip_or_isin():
    for name, ex in extracts().items():
        assert identifiers.find(ex) == [], name
        text = MARKET.joinpath(f"{name}.json").read_text().lower()
        assert '"cusip"' not in text and '"isin"' not in text


def test_scanner_finds_real_identifiers_and_ignores_quantities():
    hits = identifiers.find({"a": [{"b": "037833100"}], "c": {"d": ["US0378331005"]}, "CuSiP": "x"})
    assert hits == ["$.a[0].b=037833100", "$.c.d[0]=US0378331005", "$.CuSiP"]
    assert identifiers.find({"isin": None}) == ["$.isin"]
    clean = {"shares": "123456789.00", "accession": "0001162044-25-001222", "n": "037833101",
             "url": "https://www.sec.gov/Archives/edgar/data/1281790/000116204425001222/primary_doc.xml"}
    assert identifiers.find(clean) == []
    assert identifiers.is_cusip("037833100") and not identifiers.is_cusip("123456789.00")


# ---- VB-23: recorded N-PORT filings hold stand-ins, never an equity CUSIP or ISIN ----

def nport_entries():
    for book in sorted(PRACTICE):
        for r in json.loads((FIXTURES / book / "snapshot/manifest.json").read_text())["responses"]:
            if nport.is_filing_xml(r["url"]):
                yield book, r


def id_hits_outside_treasuries(xml: bytes) -> list[str]:
    """Every element text or attribute value that `identifiers` calls a CUSIP or ISIN, outside a
    US Treasury holding."""
    root = ET.fromstring(xml)
    ust = {id(e) for i in root.iter(f"{NS}invstOrSec") if i.findtext(f"{NS}issuerCat") == "UST"
           for e in i.iter()}
    return [v for e in root.iter() if id(e) not in ust
            for v in [(e.text or "").strip(), *e.attrib.values()] if identifiers.is_cusip(v) or identifiers.is_isin(v)]


def test_recorded_nport_files_hold_no_equity_cusip_or_isin():
    entries = list(nport_entries())
    assert len(entries) == 4
    for book, r in entries:
        assert r["masked"] == "nport-identifiers", r["url"]
        xml = gzip.decompress((FIXTURES / book / "snapshot" / r["file"]).read_bytes())
        assert id_hits_outside_treasuries(xml) == [], r["url"]
        assert b"ID-0001" in xml and nport.mask(xml) == (xml, 0)


def with_check_digit(base: str, check) -> str:
    """A made-up identifier: `base` plus the one digit `check` accepts. No real security's."""
    return next(base + d for d in "0123456789" if check(base + d))


def test_fetch_masks_identifiers_and_option_still_matches_its_stock(tmp_path):
    cusip = with_check_digit("ZZ9W1D6Q", identifiers.is_cusip)
    isin = with_check_digit("XS" + cusip[:9], identifiers.is_isin)
    bill = with_check_digit("ZZ9TBL1L", identifiers.is_cusip)
    assert identifiers.is_cusip(cusip) and identifiers.is_isin(isin) and identifiers.is_cusip(bill)
    # the option's names differ from the share row's, so only the identifiers can match them
    call = syn_option("Widgets Class A, June 21, 2024, Call @ $20", "Call", "20", "2024-06-21",
                      ref="Widgets Class A Ordinary Shares",
                      ref_ids=f'<identifiers><cusip value="{cusip}"/><ticker value="WIDG"/></identifiers>')
    flex = syn_option("Widgets Class A, June 21, 2024, Put @ $20", "Put", "20", "2024-06-21",
                      ref="Widgets Class A Ordinary Shares",
                      ids='<identifiers><other otherDesc="Internal Identifier" value="WIDG FLEX P20"/></identifiers>',
                      ref_ids=f'<identifiers><isin value="{isin}"/><ticker value="WIDG"/></identifiers>')
    ust = (f"<invstOrSec><name>United States Treasury</name><title>US Treasury Bill</title><cusip>{bill}</cusip>"
           "<balance>1000</balance><units>PA</units><curCd>USD</curCd><valUSD>990</valUSD><assetCat>DBT</assetCat>"
           "<issuerCat>UST</issuerCat><debtSec><maturityDt>2024-06-27</maturityDt><couponKind>None</couponKind>"
           "<annualizedRt>0</annualizedRt></debtSec></invstOrSec>")
    world = syn_world(options=[call, flex], extra=ust,
                      stock_ids=f'<cusip>{cusip}</cusip><identifiers><isin value="{isin}"/></identifiers>')
    snap = sources.fetch(sources.Fund(SYN_CIK, SYN_SERIES), SYN_DATE, {"keep": ["underlying=Widgets"]},
                         tmp_path / "syn", Client(UA, FakeTransport(world), clock=FakeClock(), sleep=lambda s: None))

    url = next(u for u in world if nport.is_filing_xml(u))
    entry = Snapshot(snap).responses[url]
    xml = gzip.decompress((snap / entry["file"]).read_bytes())
    assert entry["masked"] == "nport-identifiers" and entry["size"] == len(xml)
    assert cusip.encode() not in xml and isin.encode() not in xml
    assert bill.encode() in xml and b'<ticker value="WIDG"/>' in xml and b"<cusip>N/A</cusip>" in xml
    assert id_hits_outside_treasuries(xml) == []
    h = nport.parse(xml, url)
    stock = h.stocks[0]
    assert stock["ids"] == {"cusip": "ID-0001", "isin": "ID-0002"}
    assert [o["ref_ids"] for o in h.options] == [{"cusip": "ID-0001", "ticker": "WIDG"},
                                                 {"isin": "ID-0002", "ticker": "WIDG"}]
    assert h.options[1]["ids"] == {"other": "Internal Identifier: ID-0003-FLEX"}
    assert all(build.same_security(o, stock) for o in h.options)
    assert nport.mask(xml) == (xml, 0)

    ex = build.build_extract(snap)
    assert [d["reason"] for d in ex["flex_dropped"]] == ["the filing calls it FLEX"]
    assert [(r["kind"], r["ticker"]) for r in ex["rows"] if r["kind"] in ("option", "stock")] == [
        ("option", "WIDG"), ("stock", "WIDG")]
    assert [r["price"] for r in ex["rows"] if r["kind"] == "stock"] == ["21.81"]


def test_stand_ins_never_match_across_filings():
    o = {"ref_ids": {"cusip": "ID-0001"}, "ref_title": "Widgets Class A", "ref_name": "", "source_url": "a"}
    s = {"ids": {"cusip": "ID-0001"}, "title": "Example Widgets Inc", "name": "", "source_url": "b"}
    assert not build.same_security(o, s)
    assert build.same_security(o, {**s, "source_url": "a"})
    assert build.same_security({**o, "ref_title": "Example Widgets"}, s)


def test_mask_snapshot_masks_a_recorded_filing_in_place(tmp_path):
    cusip = with_check_digit("ZZ9W1D6Q", identifiers.is_cusip)
    world = syn_world(stock_ids=f"<cusip>{cusip}</cusip>")
    snap = Snapshot.create(tmp_path / "s", {"fund": {}})
    for url, resp in world.items():
        snap.put(url, resp)
    snap.write_manifest()
    assert sources.mask_snapshot(tmp_path / "s") == 1
    again = Snapshot(tmp_path / "s")
    url = next(u for u in world if nport.is_filing_xml(u))
    assert again.responses[url]["masked"] == "nport-identifiers"
    assert again.read(url) == world[url].body.replace(cusip.encode(), b"ID-0001")
    assert all("masked" not in r for u, r in again.responses.items() if u != url)
    assert sources.mask_snapshot(tmp_path / "s") == 0


# ---- metric 3: price = value / shares of the cited share row, to the cent ----

def test_stock_prices_are_value_over_shares_of_the_cited_row():
    for name, ex in extracts().items():
        stocks = [r for r in ex["rows"] if r["kind"] == "stock"]
        assert stocks, name
        for row in stocks:
            value, shares = Decimal(row["value_usd"]), Decimal(row["shares"])
            assert Decimal(row["price"]) == (value / shares).quantize(Decimal("0.01"), ROUND_HALF_UP)
            # read the cited share row straight from the recorded filing, not through nport.parse
            root = ET.fromstring(raw(name, row["source_url"]))
            src = [i for i in root.iter(f"{NS}invstOrSec")
                   if i.findtext(f"{NS}title") == row["issuer"] and i.findtext(f"{NS}units") == "NS"]
            assert len(src) == 1, row
            assert Decimal(src[0].findtext(f"{NS}balance")) == shares
            assert Decimal(src[0].findtext(f"{NS}valUSD")) == value


@pytest.mark.parametrize("name", ["camelot-2025-09-30", "camelot-2025-12-31"])
def test_camelot_holds_the_akamai_pair_a_second_stock_and_their_shares(name):
    ex = extracts()[name]
    opts = [r for r in ex["rows"] if r["kind"] == "option"]
    akam = {(r["right"], r["strike"], r["expiry"]) for r in opts if r["ticker"] == "AKAM"}
    assert akam == {("call", "75.00", "2027-01-15"), ("put", "75.00", "2027-01-15")}
    second = [r for r in opts if r["ticker"] != "AKAM"]
    assert len(second) == 1 and second[0]["ticker"] == "CVX"
    assert any("Second stock: Chevron" in n for n in ex["notes"])
    assert {r["ticker"] for r in ex["rows"] if r["kind"] == "stock"} == {"AKAM", "CVX"}
    assert not [r for r in ex["rows"] if r["kind"] == "dividend" and r["ticker"] == "AKAM"]
    assert any(n.startswith("Akamai") and "no dividend rows" in n for n in ex["notes"])
    assert [r for r in ex["rows"] if r["kind"] == "dividend" and r["ticker"] == "CVX"]


# ---- metric 4: ZEGA, 31 Oct 2026, priced at the 30 Oct close ----

def test_zega_priced_friday_with_three_spy_puts_and_every_treasury():
    ex = extracts()["zega-2026-10-31"]
    assert ex["as_of"] == "2026-10-31" and ex["priced_on"] == "2026-10-30"
    assert "31 Oct 2026 is a Saturday; priced at the Friday 30 Oct 2026 close." in ex["notes"]
    opts = [r for r in ex["rows"] if r["kind"] == "option"]
    assert sorted((r["ticker"], r["right"], r["strike"], r["expiry"]) for r in opts) == [
        ("SPY", "put", "650.00", "2026-12-18"), ("SPY", "put", "750.00", "2027-06-30"),
        ("SPY", "put", "765.00", "2027-09-17")]
    assert not [r for r in ex["rows"] if r.get("strike") == "220.01"]
    # every Treasury in the filing, counted straight from the recorded XML
    root = ET.fromstring(raw("zega-2026-10-31", ex["filing"]["source_url"]))
    want = {(Decimal(i.findtext(f"{NS}debtSec/{NS}annualizedRt")), i.findtext(f"{NS}debtSec/{NS}maturityDt"))
            for i in root.iter(f"{NS}invstOrSec") if i.findtext(f"{NS}issuerCat") == "UST"}
    got = {(Decimal(r["coupon_pct"]), r["maturity"]) for r in ex["rows"] if r["kind"] == "treasury"}
    assert len(want) == 3 and got == want
    assert {r["date"] for r in ex["rows"] if r["kind"] == "rate"} == {"2026-10-30"}
    spy = next(r for r in ex["rows"] if r["kind"] == "stock")
    # ZEGA's own N-CSRS (0001999371-26-028137), notional / contracts / 100, gives 755.72
    assert spy["ticker"] == "SPY" and spy["price"] == "755.72"
    assert spy["held_by"] != ex["fund"]["name"] and "835663" in spy["source_url"]


def test_zega_220_01_call_is_dropped_as_flex():
    ex = extracts()["zega-2026-10-31"]
    assert len(ex["flex_dropped"]) >= 1
    assert {"right": "call", "strike": "220.01", "expiry": "2026-12-31"}.items() <= ex["flex_dropped"][0].items()
    h = nport.parse(raw("zega-2026-10-31", ex["filing"]["source_url"]), ex["filing"]["source_url"])
    puts = [o for o in h.options if o["right"] == "put"]
    assert len(puts) == 3 and all(build.flex_reason(o) is None for o in puts)


def test_every_dividend_row_has_an_ex_date_and_says_how_it_was_set():
    for ex in extracts().values():
        for r in (r for r in ex["rows"] if r["kind"] == "dividend"):
            assert r["ex_date"] > ex["priced_on"] and r["scenario"] is True
            assert r["note"].startswith("Projected: ") and "third Friday" in r["note"]
            assert Decimal(r["note"].split()[1]) == Decimal(r["amount_per_share"])
    spy = [r for r in extracts()["zega-2026-10-31"]["rows"] if r["kind"] == "dividend"]
    assert [r["ex_date"] for r in spy] == ["2026-12-18", "2027-03-19", "2027-06-18", "2027-09-17"]
    assert {r["amount_per_share"] for r in spy} == {"1.8950"}  # 7.58 / 4, fiscal year to 30 Sep 2026


# ---- metric 5: fund and date are inputs; replays give byte-identical files ----

@pytest.mark.parametrize("name", sorted(PRACTICE))
def test_cli_fetch_then_build_reproduces_the_committed_extract(name, tmp_path, monkeypatch):
    book = FIXTURES / name
    replay = ReplayTransport(book / "snapshot")
    monkeypatch.setattr(http, "UrllibTransport", lambda: replay)
    monkeypatch.setenv(http.USER_AGENT_ENV, UA)
    cik, series, as_of = PRACTICE[name]
    cli.main(["marketdata", "fetch", "--cik", cik, "--series", series, "--date", as_of,
              "--selection", str(book / "selection.json"), "--out", str(tmp_path / "snap")])
    cli.main(["marketdata", "build", "--snapshot", str(tmp_path / "snap"), "--out", str(tmp_path / "x.json")])
    assert (tmp_path / "x.json").read_bytes() == MARKET.joinpath(f"{name}.json").read_bytes()
    assert (tmp_path / "snap/manifest.json").read_bytes() == (book / "snapshot/manifest.json").read_bytes()
    for f in (book / "snapshot/files").iterdir():
        assert gzip.decompress((tmp_path / "snap/files" / f.name).read_bytes()) == gzip.decompress(f.read_bytes())
    assert replay.calls and all(h["User-Agent"] == UA for _, h in replay.calls)


def test_build_is_byte_identical_across_processes(tmp_path):
    snap = FIXTURES / "zega-2026-10-31" / "snapshot"
    outs = []
    for seed, tz in (("0", "UTC"), ("4242", "Pacific/Kiritimati")):
        out = tmp_path / f"{seed}.json"
        env = {**os.environ, "PYTHONHASHSEED": seed, "TZ": tz}
        subprocess.run([sys.executable, "-m", "valuation_bench.cli", "marketdata", "build",
                        "--snapshot", str(snap), "--out", str(out)], env=env, check=True, capture_output=True)
        outs.append(out.read_bytes())
    assert outs[0] == outs[1] == MARKET.joinpath("zega-2026-10-31.json").read_bytes()


def test_a_different_fund_and_date_fetch_different_sources(tmp_path):
    t = FakeTransport(syn_world())
    snap = sources.fetch(sources.Fund(SYN_CIK, SYN_SERIES), SYN_DATE, {"keep": ["underlying=Widgets"]},
                         tmp_path / "syn", Client(UA, t, clock=FakeClock(), sleep=lambda s: None))
    ex = build.build_extract(snap)
    camelot = {r["url"] for r in json.loads((FIXTURES / "camelot-2025-09-30/snapshot/manifest.json")
                                            .read_text())["responses"]}
    fetched = {u for u, _ in t.calls}
    assert nport.submissions_url(SYN_CIK) in fetched and not fetched & (camelot - {build.TICKERS_URL})
    assert ex["fund"] == {"cik": SYN_CIK, "series_id": SYN_SERIES, "name": "Synthetic Practice Fund"}
    assert ex["as_of"] == ex["priced_on"] == "2024-03-28"
    assert [r["price"] for r in ex["rows"] if r["kind"] == "stock"] == ["21.81"]
    assert ex != extracts()["camelot-2025-09-30"]


# ---- guardrail 1: only sec.gov and home.treasury.gov ----

@pytest.mark.parametrize("url", ["https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10",
                                 "https://query1.finance.yahoo.com/v7/finance/quote?symbols=SPY",
                                 "http://www.sec.gov/files/company_tickers.json"])
def test_client_refuses_other_hosts(url):
    t = FakeTransport({})
    with pytest.raises(HostNotAllowed):
        Client(UA, t).get(url)
    assert t.calls == []


def _cli_fetch(tmp_path, monkeypatch, world, as_of=SYN_DATE, ua=UA):
    t = FakeTransport(world)
    monkeypatch.setattr(http, "UrllibTransport", lambda: t)
    if ua:
        monkeypatch.setenv(http.USER_AGENT_ENV, ua)
    else:
        monkeypatch.delenv(http.USER_AGENT_ENV, raising=False)
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"keep": ["underlying=Widgets"]}))
    with pytest.raises(SystemExit) as e:
        cli.main(["marketdata", "fetch", "--cik", SYN_CIK, "--series", SYN_SERIES, "--date", as_of.isoformat(),
                  "--selection", str(sel), "--out", str(tmp_path / "snap")])
    assert not (tmp_path / "snap").exists()
    return e.value.code, t


def test_cli_exit_codes(tmp_path, monkeypatch, capsys):
    code, _ = _cli_fetch(tmp_path, monkeypatch, syn_world(), as_of=date(2024, 2, 29))
    assert code == 1 and "FilingNotFound" in capsys.readouterr().err
    code, _ = _cli_fetch(tmp_path, monkeypatch, syn_world(rates_on=date(2024, 3, 27)))
    assert code == 1 and "RateDateMissing" in capsys.readouterr().err
    monkeypatch.setattr(treasury, "csv_url", lambda year: "https://fred.stlouisfed.org/graph/fredgraph.csv")
    code, t = _cli_fetch(tmp_path, monkeypatch, syn_world())
    assert code == 1 and "HostNotAllowed" in capsys.readouterr().err
    assert all(urlsplit(u).hostname in http.ALLOWED_HOSTS for u, _ in t.calls)
    code, t = _cli_fetch(tmp_path, monkeypatch, syn_world(), ua=None)
    assert code == 2 and http.USER_AGENT_ENV in capsys.readouterr().err and t.calls == []


# ---- guardrail 2: FLEX left out, every other option American ----

def test_flex_dropped_listed_options_american_odd_expiry_fails():
    for ex in extracts().values():
        assert all(r["exercise_style"] == "American" for r in ex["rows"] if r["kind"] == "option")
    ex = syn_extract(options=[
        syn_option("Example Widgets Inc FLEX, June 21, 2024, Call @ $20", "Call", "20", "2024-06-21"),
        syn_option("Example Widgets Inc, June 21, 2024, Call @ $20.01", "Call", "20.01", "2024-06-21"),
        syn_option("Example Widgets Inc, June 28, 2024, Put @ $19.50", "Put", "19.5", "2024-06-28"),
        syn_option("Example Widgets Inc, April 30, 2024, Put @ $19", "Put", "19", "2024-04-30")])
    assert [d["reason"] for d in ex["flex_dropped"]] == ["the filing calls it FLEX",
                                                         "strike 20.01 is not a multiple of $0.50"]
    opts = [r for r in ex["rows"] if r["kind"] == "option"]
    assert [(r["strike"], r["exercise_style"]) for r in opts] == [("19.50", "American"), ("19.00", "American")]
    with pytest.raises(build.BuildError, match="not a listed expiry"):
        syn_extract(options=[syn_option("Example Widgets Inc, June 11, 2024, Call @ $20", "Call", "20",
                                        "2024-06-11")])


# ---- guardrail 3: declared User-Agent, under 10 requests a second, no live network ----

def test_user_agent_and_rate_limit_hold_through_retries():
    clock = FakeClock()
    t = FakeTransport(syn_world(), fail_first=2, clock=clock)
    times = t.times
    client = Client(UA, t, clock=clock, sleep=clock.sleep)
    for url in syn_world():
        assert client.get(url).status in (200, 404)
    assert len(times) == 3 * len(syn_world())  # two 503s then the answer, for every URL
    assert all(h == {"User-Agent": UA} for _, h in t.calls)
    assert max(sum(1 for x in times if s <= x < s + 1) for s in times) < 10
    with pytest.raises(ValueError):
        Client(UA, t, max_rps=10)
    with pytest.raises(http.MissingUserAgent):
        Client("  ", t)


def test_tests_cannot_reach_the_network():
    with pytest.raises(OSError, match="must not reach the network"):
        socket.create_connection(("www.sec.gov", 443), timeout=1)
    with pytest.raises(OSError):
        urllib.request.urlopen("https://home.treasury.gov/", timeout=1)


# ---- guardrail 4: practice data only ----

def test_only_practice_books_ship(tmp_path):
    assert {p.name for p in FIXTURES.iterdir()} == set(PRACTICE)
    assert set(extracts()) == set(PRACTICE)
    for name, (cik, series, as_of) in PRACTICE.items():
        ex = extracts()[name]
        assert (ex["fund"]["cik"], ex["fund"]["series_id"], ex["as_of"]) == (cik, series, as_of)
        assert {p["cik"] for p in ex["price_from"]} <= PRACTICE_PRICE_FROM
        inputs = json.loads((FIXTURES / name / "snapshot/manifest.json").read_text())["inputs"]
        assert (inputs["fund"]["cik"], inputs["as_of"]) == (cik, as_of)
    for argv in (["fetch", "--date", "2025-09-30", "--selection", "s.json", "--out", "o"],
                 ["fetch", "--cik", "1281790", "--selection", "s.json", "--out", "o"],
                 ["build", "--out", "o.json"]):
        with pytest.raises(SystemExit) as e:
            cli.main(["marketdata", *argv])
        assert e.value.code == 2
