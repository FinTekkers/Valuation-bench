"""`fetch`: download every source a fund, date and selection need into a snapshot.

It runs the same pipeline as `build` (`build.extract`), with a `get` that downloads through the
rate-limited client and records each response, so the snapshot holds exactly what a build reads.
An N-PORT filing is masked (`nport.mask`) before it is recorded, so no CUSIP, ISIN or `other`
identifier other than a US Treasury's is ever saved; `build` reads the same masked document.
Nothing here has a default fund or date: the caller (this repo's practice books, or a private
repo's own) always names them.
"""
from __future__ import annotations

import shutil
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from . import nport
from .build import extract
from .http import Client, Response
from .snapshot import Snapshot


@dataclass(frozen=True)
class Fund:
    cik: str
    series_id: str | None = None

    def as_input(self) -> dict:
        return {"cik": str(int(self.cik)), "series_id": self.series_id}


def inputs(fund: Fund, as_of: date, selection: dict) -> dict:
    """The fetch inputs a snapshot records. `selection` is {"keep": [...], "price_from": [...],
    "notes": [...]}: the rows to keep, the funds a stock price may come from, the book's notes."""
    unknown = set(selection) - {"keep", "price_from", "notes"}
    if unknown or not selection.get("keep"):
        raise ValueError(f"a selection needs a non-empty 'keep' list (unknown keys: {sorted(unknown)})")
    return {"fund": fund.as_input(), "as_of": as_of.isoformat(), "keep": list(selection["keep"]),
            "price_from": [Fund(p["cik"], p.get("series_id")).as_input() for p in selection.get("price_from", [])],
            "notes": list(selection.get("notes", []))}


def fetch(fund: Fund, as_of: date, selection: dict, out: Path, client: Client) -> Path:
    out = Path(out)
    created = not out.exists()
    snap = Snapshot.create(out, inputs(fund, as_of, selection))

    def get(url: str) -> Response:
        if url not in snap.responses:
            record(snap, url, client.get(url))
        return snap.response(url)

    try:
        extract(snap.inputs, get)
    except BaseException:
        shutil.rmtree(out) if created else shutil.rmtree(out / "files", ignore_errors=True)
        raise
    snap.write_manifest()
    return out


def record(snap: Snapshot, url: str, resp: Response) -> None:
    """Put `resp` in `snap`, masking it first when it is an N-PORT filing. The masked flag follows the
    URL alone, so a body that was already masked is still recorded as masked."""
    if nport.is_filing_xml(url):
        snap.put(url, Response(resp.status, resp.headers, nport.mask(resp.body)[0]), masked=True)
    else:
        snap.put(url, resp)


def mask_snapshot(dir: Path) -> int:
    """Mask the N-PORT filings of an already recorded snapshot in place and rewrite its manifest;
    nothing is downloaded. Returns how many identifier values were replaced."""
    snap = Snapshot(dir)
    if not snap.inputs:
        raise FileNotFoundError(f"{dir} has no manifest.json")
    total = 0
    for url in sorted(snap.responses):
        if nport.is_filing_xml(url):
            resp = snap.response(url)
            body, n = nport.mask(resp.body)
            snap.put(url, Response(resp.status, resp.headers, body), masked=True)
            total += n
    snap.write_manifest()
    return total
