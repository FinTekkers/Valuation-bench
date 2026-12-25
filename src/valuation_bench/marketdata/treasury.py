"""Daily Treasury par yield curve rates from home.treasury.gov (never FRED)."""
from __future__ import annotations

import csv
import io
from datetime import date, datetime
from decimal import Decimal

BASE = "https://home.treasury.gov/resource-center/data-chart-center/interest-rates"


class RateDateMissing(Exception):
    pass


def csv_url(year: int) -> str:
    return (f"{BASE}/daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve"
            f"&field_tdr_date_value={year}&page&_format=csv")


def parse(body: bytes, on: date, url: str) -> list[dict]:
    """One row per published tenor on `on`, in the CSV's column order. Blank tenors are skipped."""
    reader = csv.reader(io.StringIO(body.decode("utf-8-sig")))
    header = next(reader)
    for line in reader:
        if line and datetime.strptime(line[0], "%m/%d/%Y").date() == on:
            return [{"kind": "rate", "curve": "par_yield", "date": on.isoformat(), "tenor": tenor,
                     "par_yield_pct": Decimal(v), "source_url": url}
                    for tenor, v in zip(header[1:], line[1:]) if v.strip()]
    raise RateDateMissing(f"no Treasury par yields for {on.isoformat()} in {url} (a holiday?)")
