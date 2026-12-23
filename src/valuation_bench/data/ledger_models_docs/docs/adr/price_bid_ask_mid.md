# ADR: Bid, ask and price on `PriceProto`

## Status

Accepted (LM-508). Proto rename and two new fields; wrappers, validators,
serializers and pricer inputs in Java, Python, JS/TS and Rust. Consumers
adopt it in their own items.

Amended (LM-531, owner ruling 1 Dec 2026): field 10 is named `price` again,
and the wrapper kind for it is `PRICE`. See "LM-531: field 10 is `price`
again" below. The filename keeps `mid` so existing links still work.

## Context

`PriceProto` held one number, field 10 `price`, so the side of the market was
lost. FedInvest publishes buy, sell and end of day for every Treasury, but
only end of day was kept. A corporate bond quote like 81.375 is a bid, with
nowhere to say so. High-yield bid/ask spreads are often 0.25 to 1 point, so
the side matters for valuation.

## Decision

### Proto

| Field | Number | Type | Meaning |
| --- | --- | --- | --- |
| `price` | `10` | `DecimalValueProto` | For a quote, the mid (bid/ask midpoint) when published; for a trade (our own or a reported market trade), the executed price; for a close or end-of-day value, that value. Named `mid` from LM-508 to LM-531. |
| `bid` | `14` | `DecimalValueProto` | The price a buyer quotes. |
| `ask` | `15` | `DecimalValueProto` | The price a seller quotes. |

- **Rename, not replace.** Field 10 keeps its number and type, so every
  price stored before this change reads back with no migration. A new
  field plus a deprecated `price` would leave two fields meaning the same
  thing forever. The cost is a source break in the generated accessors and
  the JSON name, which the owner accepted (see `docs/release-notes/lm-508.md`).
- **14 and 15** are the next free numbers after `price_source = 13`.
- **One unit.** `price_type` is the unit of all three numbers. No per-side
  unit and no new enum: a quote whose sides are in different units is not a
  quote.
- **Validity.** At least one of price, bid and ask is set (a non-empty
  `unscaled_value`; zero is valid), and ask ≥ bid when both are set. The
  validators report the first on `price` and the second on `ask`.

The proto comment is the spec.

### Resolution order

One number, for callers that need one:

1. `price` if set → kind `PRICE`;
2. else `(bid + ask) / 2` when both are set → kind `DERIVED_MID`;
3. else `bid` → kind `BID`;
4. else `ask` → kind `ASK`;
5. else none: Java `null`, Python `ModelValidationError` on `price`, JS a
   `ModelValidationError` on `price`, Rust `Error::Validation` on `price`.

A set price wins even when bid and ask are also set: a producer that
publishes one (e.g. FedInvest end of day, or an executed trade) means it.

### The kind lives in the wrappers

`PRICE`, `DERIVED_MID`, `BID` and `ASK` are a wrapper enum in each language
(Java `PriceQuote.Kind`, Python `PriceKind`, JS `PriceKind`, Rust
`PriceKind`), not a proto enum: it is derived from which fields are set, so
storing it could only disagree with them.

The accessor is `getPriceKind()`, not `getPriceSource()`: `PriceProto`
already has field 13 `price_source` (MARKET / TRADE), and the generated
`getPriceSource()` would mean something else.

### Wrapper API

- `getPriceQuote()` (Python `get_price_quote()`, Rust `try_price_quote()`)
  returns the value and its kind together. **New code should use it**, so it
  cannot treat a bid as a price by accident.
- `getPrice()` (Python `get_price()`, Rust `try_price()`) keeps its name and
  return type and returns the resolved value. It is the compatibility path:
  every existing caller compiles unchanged and, on price-only data, gets the
  same number.
- `getPriceKind()` returns the kind alone.
- `getRawPrice()` (Python `get_raw_price()`, Rust `try_raw_price()`),
  `getBid()`, `getAsk()` return the raw fields, or null / None /
  `undefined` when unset.
- Builders take any mix: Java `Price.forQuote`, Python `Price.create_quote`,
  JS `Price.createQuote`, Rust `PriceProtoBuilder::price / bid / ask`. The
  one-number helpers write field 10, so their bytes are unchanged.

### Exact midpoint

The midpoint is computed on the unscaled integers, never in binary floating
point and never by a division with a precision limit:

- bring both values to the larger scale and add them;
- an even sum is halved at that scale; an odd sum is multiplied by 5 at one
  place more.

So `99 + 101 → 100`, `99.0 + 101.0 → 100.0` and `99.5 + 100 → 99.75`.
Halving always terminates in base 10, so this is exact, and all four
languages return the same value and scale. Java's `BigDecimal.divide(2)`
gives the same result. `decimal.js` division (20 digits by default) and
Python `Decimal` division (28 digits by default) would round, so neither is
used. Rust's `rust_decimal` holds at most 28 decimal places; a midpoint that
needs more is an `Error`, never rounded. The shared cases in
`test-fixtures/price/lm-508-cases.json` include a 29-digit midpoint.

### Pricer inputs

`ProductInputs.forSecurity` (and its Python, JS and Rust counterparts) puts
the resolved value into `clean_price` / `unit_price`. Price, bid or ask is
copied as is; only a derived midpoint is a new decimal. A bid-only quote is
therefore valued at its bid; before, it had no price. Under "models first"
this rule belongs here, not in each service.

### Market price vs resolved price

LM-632 adds a second proto-level reader, next to the resolved price. Both
read the proto as given (a link is not hydrated), return a
`DecimalValueProto`, compute any midpoint exactly as above, and return no
value when price, bid and ask are all unset, never 0 or 100.

| | Order | JS | Python | Java | Rust |
|---|---|---|---|---|---|
| Resolved price | price; else the bid/ask midpoint; else the one side | `resolvedPriceDecimal` | `Price.get_price` (`product_inputs.for_security`) | `Price.getPrice` (`ProductInputs.forSecurity`) | `resolved_price_decimal` |
| Market price | the bid/ask midpoint; else the one side; else price | `marketPriceDecimal` | `market_price_decimal` | `PriceQuote.marketPriceDecimal` | `market_price_decimal` |

- **Use `resolvedPriceDecimal` for pricer and trade inputs.** A trade's
  executed price, or a close a pricer is asked to value at, is `price`; a
  quote beside it does not replace it. This order is unchanged.
- **Use `marketPriceDecimal` for market prices**, such as a treasury curve
  or any display of where the market is. FedInvest publishes an end-of-day
  `price` of 100 alongside its bid and ask; read price-first, every point of
  the curve is a flat 100. Read market-first, the live bid/ask midpoint wins
  and `price` is only the fallback when neither side is set.
- "Market" here means the market-side value. It is not `price_source`
  MARKET, which Java's `PriceRules.isMarketPrice` checks.
- Neither reader returns a kind. A caller that needs to tell a bid-only
  value from a midpoint reads `bid` and `ask` itself, or uses
  `getPriceQuote` / `get_price_quote` / `try_price_quote`.
- The shared cases are in `test-fixtures/price/lm-632-market-cases.json`,
  including a 29-digit midpoint.

### Choosing a side: `PriceSide` (LM-518, Python only for now)

`PriceKind` says what `get_price()` *resolved to*. `PriceSide` (`MID`,
`BID`, `ASK`) says which side the caller *asks for* when valuing. Python's
`for_security(..., price_side=)` and `ValuationService.run_valuation(...,
price_side=)` take it as a keyword; the default `MID` is the resolution
above (price, else the midpoint, else the one side), unchanged; LM-531 did
not rename it, as it is a request-side choice, not field 10. `BID` or `ASK`
sends that raw side as `clean_price` / `unit_price` and **never falls back** to price or the other side: a side that
is unset (or present but empty) raises `MissingPriceSideError`, a
`ModelValidationError` on field `bid` or `ask` whose message names the side,
before any request is built. The caller's `PriceProto` is only read. Bid and
ask analytics are two calls, one per side. Java, JS and Rust gain it in a
follow-up item.

## Consequences

- Source break for every consumer that uses the generated accessor, the JSON
  name or the violation field name. Listed in
  `docs/release-notes/lm-508.md` and, for the rename back, in
  `docs/release-notes/lm-531.md`.
- A consumer on an older release reads a bid-only or ask-only price as no
  price. Producers write price-only until consumers have upgraded.
- `wire-diff.py` rule `lm508` allows exactly the rename and the two
  additions.

## LM-531: field 10 is `price` again

LM-508 named field 10 `mid`, but it also holds numbers that are not
midpoints: equity closes, FedInvest end of day, our own transaction prices
(`price_source` TRADE) and, later, reported market trades (e.g. FINRA
TRACE). The owner ruled on 1 Dec 2026 to name it `price` again.

- **Name and comment only.** Number `10` and type `DecimalValueProto` are
  unchanged, so stored bytes read back the same. `wire-diff.py` rule `lm531`
  allows exactly this rename. `bid` and `ask` are unchanged.
- **The proto comment says what it holds**: for a quote, the mid when
  published; for a trade, the executed price; for a close or end-of-day
  value, that value.
- **Wrapper kind `PRICE`.** The kind for field 10 is `PRICE` (Rust
  `PriceKind::Price`), not `MID`, so a trade or a close is not reported as a
  mid. `DERIVED_MID` stays: it really is a midpoint.
- **Raw getter `getRawPrice()`** (Python `get_raw_price()`, Rust
  `try_raw_price()`), not `getPrice()`: `getPrice()` already returns the
  resolved value, and reusing it for the raw field would silently change
  what existing callers get.
- **Validator field `price`.** `PRICE` / `PRICE_FIELD` is the current
  constant again; LM-508's field-10 constant is removed.
- `scripts/checks/no-mid-field.sh` keeps the old accessors from coming back.
- Source-breaking for consumers; see `docs/release-notes/lm-531.md`.
