# ADR: Price series (`PriceSeriesResponseProto`, `Valuation.RunPriceSeries`, `Security.GetPriceSeries`)

## Status

Accepted (LM-592, filed from LM-558). Protos, comments, type registration
and tests only. The maths ships in valuation-service under its own item.

## Context

Clients want a security's price history three ways: as traded, adjusted for
splits, and with dividends reinvested. Without a shared contract each
consumer fetches closes and corporate actions and does the maths itself, and
the results drift between services and languages.

LM-591 added the inputs: `DividendProto` and `SplitProto`
(`docs/adr/dividend.md`, `docs/adr/split.md`). Stored prices stay as traded
(`PriceTypeProto.ABSOLUTE`, `MARKET` with `CLOSE`). The LM-558 ruling is that
adjusted series are computed once, in valuation-service, and never stored as
prices or computed in the ledger-models wrappers.

## Decision

A compact series, one per requested basis, on the precedent of
[`security_metric_series.md`](security_metric_series.md): metadata once,
points that are only a date and a value.

```
PriceSeriesBasisProto    { UNKNOWN_PRICE_SERIES_BASIS = 0; RAW = 1;
                           PRICE_RETURN = 2; TOTAL_RETURN = 3; }
PriceSeriesPointProto    { LocalDateProto date = 1; DecimalValueProto value = 2; }
PriceSeriesProto         { PriceSeriesBasisProto basis = 1;
                           repeated PriceSeriesPointProto points = 2; }
PriceSeriesRequestProto  { object_type = 1; version = 2;
                           UUIDProto security_id = 10;
                           LocalDateProto start_date = 11; LocalDateProto end_date = 12;
                           repeated PriceSeriesBasisProto bases = 13;
                           LocalTimestampProto as_of = 14; }
PriceSeriesInputProto    { object_type = 1; version = 2; fields 10-14 as the request;
                           repeated PriceSeriesPointProto closes = 20;
                           repeated DividendProto dividends = 21;
                           repeated SplitProto splits = 22; }
PriceSeriesResponseProto { object_type = 1; version = 2;
                           UUIDProto security_id = 10;
                           repeated PriceSeriesProto series = 11; }
```

Two unary RPCs:

| RPC | Request | Response |
| --- | --- | --- |
| `Valuation.RunPriceSeries` | `PriceSeriesInputProto` | `PriceSeriesResponseProto` |
| `Security.GetPriceSeries` | `PriceSeriesRequestProto` | `PriceSeriesResponseProto` |

**The formulas are in one place only:** the comment on
[`PriceSeriesResponseProto`](../../ledger-models-protos/fintekkers/requests/price/price_series_response.proto).
That comment is the spec for `RAW`, `PRICE_RETURN` and `TOTAL_RETURN`, for
dividends and splits whose ex-date has no close, and for what `P_{t-1}`
means. This ADR does not restate it.

In short, and without the maths:

- **Only `Valuation.RunPriceSeries` computes.** It is stateless: everything
  it needs is in `PriceSeriesInputProto`. The wrappers in Java, Python, Rust
  and JS register the three new object types and nothing else: no ratio,
  adjustment or total-return maths (LM-558).
- **Plain messages.** No `oneof` and no nested request: the input mirrors the
  request's fields 10-14 with the same tags. `dividends` and `splits` reuse
  LM-591's `DividendProto` and `SplitProto`; there are no copies.
- **`as_of` on the input is echoed only.** It records the knowledge time the
  caller read the inputs at. Valuation does not use it.
- **Back-adjusted to `end_date`.** `PRICE_RETURN` and `TOTAL_RETURN` end at
  the raw close of the last point, so the same date can show a different
  value in two requests with different `end_date`s. This is deliberate: a
  series is always in the share units of its last date.
- **Absent never means 0.** A date with no close has no point. A range with
  no closes returns each requested series with no points.

### Who gathers the inputs

`Security.GetPriceSeries` is served by ledger-service, which hosts the
`Security` service and, per the project rules, orchestrates the
valuation, price and security calls. It reads the closes from price-service,
the dividends and splits from its own corporate-action store
(`Security.SearchCorporateActions`), builds a `PriceSeriesInputProto` and
calls `Valuation.RunPriceSeries`. Calls go one way only: ledger-service
calls price-service and valuation-service; valuation-service calls nobody
and price-service does not call ledger-service for this. There is no cycle.

### Why a separate point type

`PriceSeriesPointProto` has the same shape as `SecurityMetricPointProto`,
but the meaning differs: a metric point is a stored observation under a
knowledge time, a price-series point is derived. Reusing the metric type
would tie price series to the `security_metric` package and its
`observation_date` field name, and a later change to metric points would
ripple here.

### Why unary, not streamed

A 20-year daily series in three bases is about 15,000 points, roughly
300 KB, well under gRPC's 4 MB default. Streaming would make every client in
four languages merge chunks for no gain at today's sizes. If intraday or much
longer series are needed, a streamed RPC can be added beside these.

## Worked example

Numbers only; the formulas are in the response comment. One security,
`start_date` 2024-03-01, `end_date` 2024-03-05, a 2-for-1 split
(`from_quantity` 1, `to_quantity` 2) with ex-date 2024-03-04, and a gross
dividend of 0.50 per share with ex-date 2024-03-05. Values rounded to 6
decimal places:

| date | raw close | dividend | split | `RAW` | `PRICE_RETURN` | `TOTAL_RETURN` |
| --- | --- | --- | --- | --- | --- | --- |
| 2024-03-01 | 100.00 | | | 100.000000 | 50.000000 | 50.000000 |
| 2024-03-04 | 50.50 | | 1 → 2 | 50.500000 | 50.500000 | 50.500000 |
| 2024-03-05 | 51.00 | 0.50 | | 51.000000 | 51.000000 | 51.500000 |

Until the dividend, `TOTAL_RETURN` equals `PRICE_RETURN`. valuation-service
golden cases compare `PRICE_RETURN` and `TOTAL_RETURN` with a relative
tolerance of `1e-9`. ledger-models computes nothing, so its own tests are
exact: decoded messages equal the originals, decimal scale included.

## Consequences

- Additive only: `ObjectTypeProto` 144-146, five messages, one enum and two
  RPCs. Existing `Valuation` and `Security` RPCs and messages are unchanged.
- A Rust (tonic) server for `Valuation` or `Security` must add the new
  method, since tonic's server traits have no default bodies;
  `Status::unimplemented` is enough until the service implements it.
