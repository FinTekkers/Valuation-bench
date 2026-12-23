# ADR: Price kind, finer price sources and trade reports (LM-532)

## Status

Accepted (LM-532, owner 1 Dec 2026). Proto enums and fields, one selection
module and price-service client methods in each of Java, Python, Rust and JS.
Server-side filtering is PSR-60.

## Context

A stored price could not say whether it was a dealer quote, a trade reported
to a market or regulator, or an administrator's end-of-day valuation, nor
whether it was the day's close. MDI is about to load FINRA TRACE prints
(intraday timestamps, MDI PR #175) next to iFAST quotes. Without a way to tell
them apart, the day's last odd-lot print would become "the price" used in
valuations.

## Decision

### Source and kind are independent

`PriceSourceProto` says where a price came from; the new `PriceKindProto`
says when in the day it applies.

| `PriceSourceProto` | Number | Meaning |
| --- | --- | --- |
| `UNKNOWN_PRICE_SOURCE` | `0` | Unset; read as `MARKET` (unchanged). |
| `MARKET` | `1` | An unspecified market price. Prices stored before LM-532 read as this, so existing data is unchanged. |
| `TRADE` | `2` | The price **our own ledger transaction** executed at. Never a market print. |
| `QUOTE` | `3` | An indicative or firm dealer quote, e.g. iFAST. |
| `TRADE_REPORT` | `4` | A trade reported to a market or regulator, e.g. a TRACE print or an exchange trade. |
| `EVALUATED` | `5` | An administrator's or vendor's end-of-day valuation, e.g. FedInvest. |

`PriceKindProto price_kind = 16` on `PriceProto`: `UNKNOWN_PRICE_KIND = 0`
(existing data), `OPEN = 1`, `CLOSE = 2`, `INTRADAY = 3`. An iFAST
end-of-day quote is `QUOTE` + `CLOSE`; a TRACE print is `TRADE_REPORT` +
`INTRADAY`.

### Trade fields, flat on `PriceProto`

`trade_size = 17` (`TradeSizeProto`: decimal `quantity`, face for bonds,
plus `is_capped` for sizes such as TRACE `1MM+`, where `quantity` is a floor)
and `trade_time = 18` (`LocalTimestampProto`, set only when it differs from
`as_of`; removed by LM-673, see "No `trade_time`" below).

- **No `trade_side`** (owner ruling, 1 Dec 2026). Nothing reads it yet: the
  TRACE loader (MDI PR #175) would only fill it, and `getPrice` /
  `getClosePrice` exclude trade reports. Add it on a new number when
  something uses it.
- **No `trade_time`** (LM-673, owner ruling, 23 Dec 2026). LM-532 added
  `trade_time = 18` as "the execution time, if it differs from `as_of`". A
  trade report's `as_of` already is its execution time: PSR-60 stores an
  intraday `as_of` as given, so the field only duplicated it. Nothing wrote or
  read it and no `TRADE_REPORT` price was stored, so it is removed. `as_of` is
  the time the price applies to; for a `TRADE_REPORT`, the full execution
  timestamp. Number 18 and the name `trade_time` are `reserved` and must never
  be reused; a later trade time goes on a new number under a new item.

- **Flat, not a nested `TradeReportProto`.** The owner named these fields and
  `PriceProto` already holds `bid` / `ask` flat.
- **Set only for `TRADE_REPORT`.** Each language's price validator reports a
  violation naming `trade_size` when it is set on another source (LM-532 also
  named `trade_time`, removed by LM-673). The validator runs on write;
  prices stored before LM-532 have none of these fields, so they still
  validate clean.

### Readers exclude trade reports by default

`QueryPriceRequestProto` gains `repeated PriceSourceProto price_sources = 28`
and `repeated PriceKindProto price_kinds = 29`. Empty means no filter, with one
exception: **with `price_sources` empty, `TRADE_REPORT` prices are excluded.**
A caller that wants trade reports names `TRADE_REPORT`.

`UNKNOWN_PRICE_SOURCE` and `MARKET` are the same source on both sides: an
unset row reads as `MARKET`, and naming either matches unset and `MARKET`
rows. An unrecognised future source matches only itself and is not excluded
by the default rule.

### Client methods

Every language has one pure selection module (Java `PriceSelection`, Python
`price_selection`, Rust `wrappers::models::price_selection`, JS
`priceSelection`): the source filter, the latest price (greatest `as_of`;
ties go to the smallest uuid string, so results are deterministic) and close
selection. One fixture, `test-fixtures/price/lm-532-cases.json`, drives all
four test suites against a stub gRPC price service.

- **`getPrice(security, asOf, sources = [])`** searches `PRICE_HORIZON_1_WEEK`
  ending at `asOf`, follows `next_page_token` to the end, drops rows outside
  `[asOf - 7 days, asOf]` (so a row after `asOf` is never returned), applies
  the source filter and returns the latest. It sends no `frequency`: server
  bucketing would pick the latest row per bucket before the source filter
  runs, so a trade print could hide a quote. A security with no price in the
  last 7 days returns nothing.
- **`getClosePrice(security, date)`** reads that **UTC day** (`date_range`
  `00:00:00Z` to `23:59:59.999999999Z`, matching `PRICE_FREQUENCY_DAILY`),
  drops rows outside it and drops `TRADE_REPORT`. It returns the latest
  `CLOSE` row with no warning; else the latest remaining row with the warning
  `No CLOSE price on <date>; returned the latest <KIND> <SOURCE> price at
  <as_of>`; else nothing. It never returns an older day. A `TRADE_REPORT`
  tagged `CLOSE` is never the close.

These are price-service lookups. The existing wrapper `Price.getPrice()`
(Python `get_price()`, Rust `try_price()`), which resolves price, bid or ask,
is unchanged.

### Client-side filtering until PSR-60

Today's price-service ignores fields 28 and 29. The wrappers send them anyway
and filter on the client, so they work unchanged once PSR-60 lands. Until
then a liquid bond's week of TRACE prints costs extra bytes and pages.
PSR-60 must also land before MDI writes `TRADE_REPORT` rows, so the server
persists the new fields.

### Names

- **The zero value is `UNKNOWN_PRICE_KIND`,** not a bare
  `UNSPECIFIED`. Proto3 enum values share their package's scope, so a bare
  `UNSPECIFIED` would block every later enum in `fintekkers.models.price`.
- **`OPEN`, `CLOSE`, `INTRADAY`, `QUOTE`, `TRADE_REPORT` and `EVALUATED`
  are unprefixed.**
  The owner named them and the package already uses unprefixed names
  (`MARKET`, `TRADE`). The cost: they are now package-level names in
  `fintekkers.models.price`, and no later enum there can reuse them.
- **`PriceKindProto` is not the wrappers' `PriceKind`.** The wrapper
  `PriceKind` (`PRICE`, `DERIVED_MID`, `BID`, `ASK`; see
  `docs/adr/price_bid_ask_mid.md`) says which side of a price was read, and
  keeps its name. No wrapper accessor is added for the proto field: read
  `price.getProto().getPriceKind()`, `price.proto.price_kind`,
  `proto.price_kind()` (Rust) or `proto.getPriceKind()` (JS).
- **`is_market_price` is unchanged**: true only for `0` and `1`. `QUOTE`,
  `EVALUATED` and `TRADE_REPORT` return false, per `docs/adr/price_source.md`.
- **No `provider` field** (owner, 1 Dec 2026).

## Consequences

- Additive wire change; the `lm532` rule in `scripts/checks/wire-diff.py`
  allows exactly these additions. Field 10 is untouched.
- LM-673 removes `trade_time = 18` and reserves 18 and the name; the `lm673`
  rule in `scripts/checks/wire-diff.py` allows exactly that removal
  (`test-fixtures/removed-fields/lm-673.json`), and
  `scripts/checks/lm673-no-trade-time.sh` keeps the name out of hand-written
  code.
- `scripts/checks/lm532-proto-comments.sh` fails if the proto comments lose
  the default-exclusion rule, the kind/source examples or the `TRADE` and
  `MARKET` meanings.
- Python and JS `search()` now drop `TRADE_REPORT` rows unless the caller
  names that source. No stored row has that source today, so existing results
  are identical.
- Rollback after release: ship a patch that reverts the wrapper methods and
  the default filter; keep the proto additions, or mark `PriceProto` 16-18
  and `QueryPriceRequestProto` 28-29 `reserved` if they are ever removed.
