"""The QuantLib American option anchor table both engines must match before any book builds.

Copied exactly from QuantLib v1.34, test-suite/americanoption.cpp: the `juValues` table
(lines 259-336; Ju 1999, "An Approximate Formula for Pricing American Options", Exhibits 3 and
6), used there by `testFdValues` (lines 378-436) with `Real tolerance = 8.0e-2;` (line 393), an
absolute tolerance on the option value. Never edit CASES or TOLERANCE to make a test pass;
ANCHOR_SHA256 fingerprints them with the task tolerances in `inputs`.

As in `testFdValues`, each case is priced on flat continuously compounded r and q curves with
exercise from today to today + round(t x days a year) days; that test uses Actual/360 and 360,
the bench's day count is Actual/365 Fixed, so here it is 365. No cash dividends.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import astuple, dataclass
from datetime import date, timedelta
from types import ModuleType

from valuation_bench.american import inputs
from valuation_bench.american.inputs import OptionSpec, ZeroCurve

SOURCE = ("QuantLib v1.34 test-suite/americanoption.cpp: juValues (lines 259-336), "
          "testFdValues (lines 378-436), tolerance 8.0e-2 (line 393)")
TOLERANCE = 8.0e-2
VALUATION_DATE = date(2024, 1, 2)  # any date: the cases are in year fractions


@dataclass(frozen=True)
class AnchorCase:
    type: str  # "put" | "call"
    strike: float
    s: float  # spot
    q: float  # continuous dividend yield
    r: float  # risk-free rate, continuously compounded
    t: float  # time to maturity, years
    v: float  # volatility
    result: float  # expected value


CASES: tuple[AnchorCase, ...] = (
    #        type, strike,   spot,    q,    r,    t,     vol,   value, tol
    # These values are from Exhibit 3 - Short dated Put Options
    AnchorCase("put", 35.00, 40.00, 0.0, 0.0488, 0.0833, 0.2, 0.006),
    AnchorCase("put", 35.00, 40.00, 0.0, 0.0488, 0.3333, 0.2, 0.201),
    AnchorCase("put", 35.00, 40.00, 0.0, 0.0488, 0.5833, 0.2, 0.433),
    AnchorCase("put", 40.00, 40.00, 0.0, 0.0488, 0.0833, 0.2, 0.851),
    AnchorCase("put", 40.00, 40.00, 0.0, 0.0488, 0.3333, 0.2, 1.576),
    AnchorCase("put", 40.00, 40.00, 0.0, 0.0488, 0.5833, 0.2, 1.984),
    AnchorCase("put", 45.00, 40.00, 0.0, 0.0488, 0.0833, 0.2, 5.000),
    AnchorCase("put", 45.00, 40.00, 0.0, 0.0488, 0.3333, 0.2, 5.084),
    AnchorCase("put", 45.00, 40.00, 0.0, 0.0488, 0.5833, 0.2, 5.260),
    AnchorCase("put", 35.00, 40.00, 0.0, 0.0488, 0.0833, 0.3, 0.078),
    AnchorCase("put", 35.00, 40.00, 0.0, 0.0488, 0.3333, 0.3, 0.697),
    AnchorCase("put", 35.00, 40.00, 0.0, 0.0488, 0.5833, 0.3, 1.218),
    AnchorCase("put", 40.00, 40.00, 0.0, 0.0488, 0.0833, 0.3, 1.309),
    AnchorCase("put", 40.00, 40.00, 0.0, 0.0488, 0.3333, 0.3, 2.477),
    AnchorCase("put", 40.00, 40.00, 0.0, 0.0488, 0.5833, 0.3, 3.161),
    AnchorCase("put", 45.00, 40.00, 0.0, 0.0488, 0.0833, 0.3, 5.059),
    AnchorCase("put", 45.00, 40.00, 0.0, 0.0488, 0.3333, 0.3, 5.699),
    AnchorCase("put", 45.00, 40.00, 0.0, 0.0488, 0.5833, 0.3, 6.231),
    AnchorCase("put", 35.00, 40.00, 0.0, 0.0488, 0.0833, 0.4, 0.247),
    AnchorCase("put", 35.00, 40.00, 0.0, 0.0488, 0.3333, 0.4, 1.344),
    AnchorCase("put", 35.00, 40.00, 0.0, 0.0488, 0.5833, 0.4, 2.150),
    AnchorCase("put", 40.00, 40.00, 0.0, 0.0488, 0.0833, 0.4, 1.767),
    AnchorCase("put", 40.00, 40.00, 0.0, 0.0488, 0.3333, 0.4, 3.381),
    AnchorCase("put", 40.00, 40.00, 0.0, 0.0488, 0.5833, 0.4, 4.342),
    AnchorCase("put", 45.00, 40.00, 0.0, 0.0488, 0.0833, 0.4, 5.288),
    AnchorCase("put", 45.00, 40.00, 0.0, 0.0488, 0.3333, 0.4, 6.501),
    AnchorCase("put", 45.00, 40.00, 0.0, 0.0488, 0.5833, 0.4, 7.367),
    # Type in Exhibits 4 and 5 if you have some spare time ;-)
    #        type, strike,   spot,    q,    r,    t,     vol,   value, tol
    # values from Exhibit 6 - Long dated Call Options with dividends
    AnchorCase("call", 100.00, 80.00, 0.07, 0.03, 3.0, 0.2, 2.605),
    AnchorCase("call", 100.00, 90.00, 0.07, 0.03, 3.0, 0.2, 5.182),
    AnchorCase("call", 100.00, 100.00, 0.07, 0.03, 3.0, 0.2, 9.065),
    AnchorCase("call", 100.00, 110.00, 0.07, 0.03, 3.0, 0.2, 14.430),
    AnchorCase("call", 100.00, 120.00, 0.07, 0.03, 3.0, 0.2, 21.398),
    AnchorCase("call", 100.00, 80.00, 0.07, 0.03, 3.0, 0.4, 11.336),
    AnchorCase("call", 100.00, 90.00, 0.07, 0.03, 3.0, 0.4, 15.711),
    AnchorCase("call", 100.00, 100.00, 0.07, 0.03, 3.0, 0.4, 20.760),
    AnchorCase("call", 100.00, 110.00, 0.07, 0.03, 3.0, 0.4, 26.440),
    AnchorCase("call", 100.00, 120.00, 0.07, 0.03, 3.0, 0.4, 32.709),
    AnchorCase("call", 100.00, 80.00, 0.07, 0.00001, 3.0, 0.3, 5.552),
    AnchorCase("call", 100.00, 90.00, 0.07, 0.00001, 3.0, 0.3, 8.868),
    AnchorCase("call", 100.00, 100.00, 0.07, 0.00001, 3.0, 0.3, 13.158),
    AnchorCase("call", 100.00, 110.00, 0.07, 0.00001, 3.0, 0.3, 18.458),
    AnchorCase("call", 100.00, 120.00, 0.07, 0.00001, 3.0, 0.3, 24.786),
    AnchorCase("call", 100.00, 80.00, 0.03, 0.07, 3.0, 0.3, 12.177),
    AnchorCase("call", 100.00, 90.00, 0.03, 0.07, 3.0, 0.3, 17.411),
    AnchorCase("call", 100.00, 100.00, 0.03, 0.07, 3.0, 0.3, 23.402),
    AnchorCase("call", 100.00, 110.00, 0.03, 0.07, 3.0, 0.3, 30.028),
    AnchorCase("call", 100.00, 120.00, 0.03, 0.07, 3.0, 0.3, 37.177),
)

ANCHOR_SHA256 = "f81050d70d1d999c684fefec15dfdaf44b28cddd4faea2055e2a57ae803c1bdf"


class AnchorFailure(Exception):
    """An engine misses a QuantLib anchor case: no book is built."""


def fingerprint() -> str:
    """sha256 of the anchor table, its tolerance and the task tolerances."""
    def tol(d):
        return {k: v.to_json() for k, v in sorted(d.items())}
    blob = json.dumps({"cases": [astuple(c) for c in CASES], "tolerance": TOLERANCE,
                       "tolerances": tol(inputs.TOLERANCES),
                       "total_tolerances": tol(inputs.TOTAL_TOLERANCES),
                       "agreement_fraction": inputs.AGREEMENT_FRACTION}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def case_inputs(c: AnchorCase) -> tuple[OptionSpec, ZeroCurve]:
    expiry = VALUATION_DATE + timedelta(days=math.floor(c.t * 365 + 0.5))
    return OptionSpec(c.type, c.strike, expiry), ZeroCurve.flat(VALUATION_DATE, c.r, expiry)


def check_anchors(engines: tuple[ModuleType, ...]) -> list[str]:
    """Every case each engine misses by more than TOLERANCE (empty: all pass). An engine that
    raises on a case fails that case. A changed table or tolerance fails everything."""
    if fingerprint() != ANCHOR_SHA256:
        return [f"anchor table or tolerances changed: sha256 {fingerprint()} != {ANCHOR_SHA256}"]
    failures = []
    for engine in engines:
        for i, c in enumerate(CASES):
            opt, curve = case_inputs(c)
            try:
                got = engine.price(opt, c.s, c.v, curve, [], c.q)
            except (ValueError, ArithmeticError, RuntimeError) as exc:
                failures.append(f"{engine.NAME} case {i} {c}: raised {exc!r}")
                continue
            if not abs(got - c.result) <= TOLERANCE:
                failures.append(f"{engine.NAME} case {i} {c}: {got:.6f} vs {c.result} "
                                f"(error {abs(got - c.result):.4g} > {TOLERANCE})")
    return failures
