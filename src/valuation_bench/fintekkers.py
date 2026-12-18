"""FinTekkers valuation-service as the source of truth for bond answers.

Templates describe one bond (terms, clean price, settlement date and any CPI
readings, bill fixings or call schedule) and get back the measures
valuation-service computes for it. The security is built in memory and never
stored: nothing is read from or written to the ledger.

Modes (environment variable VB_FINTEKKERS):

- ``live`` (default): call RunValuation on VB_FINTEKKERS_ADDR (127.0.0.1:8080).
- ``record``: as live, and also save each reply into the fixture file.
- ``replay``: answer from the fixture file only (tests; offline). A request
  that was never recorded raises ``NotRecorded``.

The fixture file (VB_FINTEKKERS_FIXTURES, default tests/fixtures/fintekkers.json)
maps a request key (sha256 of the canonical request description) to the parsed
reply, so it stays readable and diffable.

Units: yields come back from the service as decimals and are returned here as
decimals too; ACCRUED_INTEREST and DV01 are in position dollars for the
DIRECTED_QUANTITY sent (``face``).
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FIXTURES = ROOT / "tests" / "fixtures" / "fintekkers.json"
SERVICE = "FinTekkers valuation-service RunValuation"


class NotRecorded(KeyError):
    """Replay mode and this request has no recorded reply."""


class ServiceError(RuntimeError):
    """valuation-service returned no usable result."""


def mode() -> str:
    return os.environ.get("VB_FINTEKKERS", "live")


def _fixture_path() -> Path:
    return Path(os.environ.get("VB_FINTEKKERS_FIXTURES", DEFAULT_FIXTURES))


_cache: dict[Path, dict] = {}


def _fixtures() -> dict:
    p = _fixture_path()
    if p not in _cache:
        _cache[p] = json.loads(p.read_text()) if p.exists() else {}
    return _cache[p]


def _save(key: str, reply: dict) -> None:
    p = _fixture_path()
    data = _fixtures()
    data[key] = reply
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(dict(sorted(data.items())), indent=1) + "\n")


def request_key(req: dict) -> str:
    return hashlib.sha256(json.dumps(req, sort_keys=True).encode()).hexdigest()[:24]


def value(req: dict) -> dict:
    """Measures for one bond request (see ``_build``). Returns
    {"measures": {NAME: float}, "call_yields": [[date, price, yield]],
    "yield_to_worst_date": str|None, "settlement_date": str|None, "warnings": [...]}."""
    key = request_key(req)
    m = mode()
    if m == "replay":
        try:
            return _fixtures()[key]
        except KeyError:
            raise NotRecorded(f"no recorded valuation-service reply for {key}: {req}") from None
    if m not in ("live", "record"):
        raise ValueError(f"VB_FINTEKKERS must be live, record or replay, not {m!r}")
    reply = _call(req)
    if m == "record":
        _save(key, reply)
    return reply


# ---------------------------------------------------------------- live calls

_stub = None


def _get_stub():
    global _stub
    if _stub is None:
        import grpc
        from fintekkers.services.valuation_service.valuation_service_pb2_grpc import ValuationStub

        addr = os.environ.get("VB_FINTEKKERS_ADDR", "127.0.0.1:8080")
        _stub = ValuationStub(grpc.insecure_channel(addr))
    return _stub


def _d(x) -> Decimal:
    return Decimal(str(x))


def _build(req: dict):
    """The ValuationRequestProto for `req`.

    req keys: product_type (TREASURY_NOTE, CORP_BOND, TBILL, TIPS, TREASURY_FRN),
    coupon (percent, e.g. 4.25), frequency (1, 2, 4), day_count
    (ACT_ACT_ICMA, THIRTY_360_US, ...), issue_date, maturity_date, settlement
    (ISO dates), clean_price (per 100), face (position face), measures (names),
    and optionally base_cpi + cpi ([[year, month, value]]), spread_bps +
    fixings ([[auction_date, high_rate_pct, bill_issue, bill_maturity]]),
    calls ([[date, price, type]]); or trade_date (+ settlement_lag) in place of settlement.
    """
    import pytz
    from fintekkers.models.position.measure_pb2 import MeasureProto as M
    from fintekkers.models.position.position_pb2 import PositionProto
    from fintekkers.models.position.position_util_pb2 import MeasureMapEntry
    from fintekkers.models.price.price_pb2 import PriceProto
    from fintekkers.models.price.price_type_pb2 import PERCENTAGE
    from fintekkers.models.security import day_count_convention_pb2 as dcc
    from fintekkers.models.security.bond.call_schedule_pb2 import (
        CallScheduleEntryProto,
        CallTypeProto,
    )
    from fintekkers.models.security.coupon_frequency_pb2 import (
        ANNUALLY,
        NO_COUPON,
        QUARTERLY,
        SEMIANNUALLY,
    )
    from fintekkers.models.security.coupon_type_pb2 import FIXED, FLOAT, ZERO
    from fintekkers.models.security.index.index_type_pb2 import CPI_U, T_BILL_13_WEEK
    from fintekkers.models.security.product_type_pb2 import ProductTypeProto
    from fintekkers.models.security.security_pb2 import (
        BondDetailsProto,
        FrnExtensionProto,
        SecurityProto,
        TipsExtensionProto,
    )
    from fintekkers.models.util.uuid_pb2 import UUIDProto
    from fintekkers.requests.valuation.product_inputs_pb2 import (
        InflationIndexInput,
        MonthlyIndexReading,
        MonthlyIndexReadings,
        ReferenceRateFixingProto,
    )
    from fintekkers.wrappers.models.security.product_inputs import MarketData, for_security
    from fintekkers.wrappers.models.util.serialization import ProtoSerializationUtil as S
    from fintekkers.wrappers.requests.valuation import ValuationRequests

    def ld(s):
        return S.serialize(date.fromisoformat(s))

    pt = req["product_type"]
    freq = {0: NO_COUPON, 1: ANNUALLY, 2: SEMIANNUALLY, 4: QUARTERLY}[req.get("frequency", 0)]
    coupon_type = {"TBILL": ZERO, "TREASURY_FRN": FLOAT}.get(pt, FIXED)
    # a deterministic uuid so the request (and its fixture key) is stable
    sec = SecurityProto(uuid=UUIDProto(raw_uuid=uuid.UUID(request_key(req) + "0" * 8).bytes),
                        product_type=ProductTypeProto.Value(pt), issuer_name=req.get("issuer", ""))
    bd = BondDetailsProto(
        coupon_rate=S.serialize(_d(req.get("coupon", 0))), coupon_type=coupon_type,
        face_value=S.serialize(Decimal(100)), issue_date=ld(req["issue_date"]),
        dated_date=ld(req["issue_date"]), maturity_date=ld(req["maturity_date"]))
    bd.coupon_frequency = freq
    if req.get("day_count"):
        bd.day_count = dcc.DayCountConventionProto.Value(req["day_count"])
    if req.get("calls"):
        bd.callable = True
        for d, px, typ in req["calls"]:
            bd.call_schedule.append(CallScheduleEntryProto(
                start_date=ld(d), price=S.serialize(_d(px)), type=CallTypeProto.Value(typ)))
    sec.bond_details.CopyFrom(bd)
    md = MarketData()
    if pt == "TIPS":
        sec.tips_extension.CopyFrom(TipsExtensionProto(
            base_cpi=S.serialize(_d(req["base_cpi"])), index_date=ld(req["issue_date"]),
            inflation_index_type=CPI_U))
        md = MarketData(cpi=InflationIndexInput(readings=MonthlyIndexReadings(readings=[
            MonthlyIndexReading(year=y, month=m, value=S.serialize(_d(v))) for y, m, v in req["cpi"]])))
    if pt == "TREASURY_FRN":
        sec.frn_extension.CopyFrom(FrnExtensionProto(
            spread=S.serialize(_d(req["spread_bps"])), reference_rate_index=T_BILL_13_WEEK,
            reset_frequency=QUARTERLY))
        md = MarketData(fixings=tuple(
            ReferenceRateFixingProto(index=T_BILL_13_WEEK, fixing_date=ld(a), rate=S.serialize(_d(r)),
                                     bill_issue_date=ld(i), bill_maturity_date=ld(m))
            for a, r, i, m in req["fixings"]))
    price = PriceProto(price=S.serialize(_d(req["clean_price"])), price_type=PERCENTAGE, security=sec)
    position = PositionProto(measures=[MeasureMapEntry(
        measure=M.DIRECTED_QUANTITY, measure_decimal_value=S.serialize(_d(req["face"])))])
    # settle on the given date (trade date = settlement, lag 0), or, with "trade_date", let the
    # service settle it "settlement_lag" (default 1) SIFMA business days later
    trade = req.get("trade_date")
    settle = date.fromisoformat(trade or req["settlement"])
    as_of = pytz.utc.localize(datetime(settle.year, settle.month, settle.day, 21))
    request = ValuationRequests.typed(S.serialize(as_of), for_security(sec, price, md), position,
                                      [M.Value(n) for n in req["measures"]])
    request.settlement_convention.CopyFrom(ValuationRequests.settlement_convention(
        S.serialize(settle), req.get("settlement_lag", 1) if trade else 0, "US_SIFMA"))
    return request


def _call(req: dict) -> dict:
    from fintekkers.models.position.measure_pb2 import MeasureProto as M
    from fintekkers.wrappers.models.util.serialization import ProtoSerializationUtil as S

    response = _get_stub().RunValuation(_build(req), timeout=30)

    def ds(d):
        return f"{d.year:04d}-{d.month:02d}-{d.day:02d}"

    out = {"measures": {}, "call_yields": [], "yield_to_worst_date": None,
           "settlement_date": None, "warnings": []}
    for e in response.measure_results:
        out["measures"][M.Name(e.measure)] = float(S.deserialize(e.measure_decimal_value))
    for c in response.call_yields:
        out["call_yields"].append([ds(c.redemption_date), float(S.deserialize(c.price)),
                                   float(S.deserialize(c.redemption_yield))])
    if response.HasField("yield_to_worst_date"):
        out["yield_to_worst_date"] = ds(response.yield_to_worst_date)
    if response.HasField("settlement_date"):
        out["settlement_date"] = ds(response.settlement_date)
    if response.HasField("summary"):
        out["warnings"] = [w.detail.message_for_user for w in response.summary.warnings]
        out["errors"] = [str(e.detail.message_for_user) for e in getattr(response.summary, "errors", [])]
    return out


def measure(reply: dict, name: str) -> float:
    try:
        return reply["measures"][name]
    except KeyError:
        raise ServiceError(f"valuation-service returned no {name}: {reply}") from None
