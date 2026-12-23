# ADR: Stock splits (`SplitProto`)

## Status

Accepted (LM-591, filed by Plan LM-558). Protos, comments, the `Split`
wrapper in Java, Python, Rust and JS, and round-trip tests only. Lot
restatement is the ledger service's; split-adjusted price series are
`Valuation.RunPriceSeries`, served by `Security.GetPriceSeries` (both
planned, not in this repo yet).

## Context

The valuation `Readme.md` assumed "stock splits will be applied to security
reference data and positions", with no record of the split itself. The
equity `ADJUSTED_COST_BASIS` comment said it would be reviewed when corporate
actions land. Without a shared split record each service would restate lots
and prices its own way.

## Decision

A plain record in `fintekkers/models/security/corporate_action/split.proto`:

```
SplitProto { object_type = 1; version = 2;
             UUIDProto uuid = 5; LocalTimestampProto as_of = 6;
             UUIDProto security_id = 10; LocalDateProto ex_date = 11;
             DecimalValueProto from_quantity = 12;
             DecimalValueProto to_quantity = 13;
             DecimalValueProto cash_in_lieu = 14; }
```

- **`from_quantity` old shares become `to_quantity` new shares.** A 10-for-1
  split is `from_quantity = 1`, `to_quantity = 10`. A 1-for-10 reverse split
  is `from_quantity = 10`, `to_quantity = 1`. Both are decimals, so a 3-for-2
  split (`2`, `3`) is exact. The record stores the two quantities, never a
  computed ratio.
- **`cash_in_lieu`** is cash per whole post-split share, paid for fractions,
  in the security's settlement currency. Unset means no cash in lieu was
  paid; it is never 0 for "none".
- **`as_of`** is knowledge time, never an effective date; `ex_date` is the
  effective date.
- Required: `security_id`, `ex_date`, `from_quantity`, `to_quantity`.

### What a split changes

- **Positions:** a split restates lot quantity and per-share cost; total cost
  is unchanged. Equity `ADJUSTED_COST_BASIS` still equals
  `UNADJUSTED_COST_BASIS` across a split: both are the restated per-share
  cost, which arrives in `ValuationRequestProto.position_input`. The measures
  do no split maths (`measure.proto`, `catalog/measures.json`).
- **Prices:** never. `PriceTypeProto.ABSOLUTE` keeps its meaning: for
  equities it is the traded close, and raw rows are `PriceSourceProto.MARKET`
  with `PriceKindProto.CLOSE`. Split-adjusted series are not stored as
  prices; they come only from `Valuation.RunPriceSeries`, served by
  `Security.GetPriceSeries`.
- **Transactions:** no `SPLIT` `TransactionTypeProto` value. A split is
  reference data about the security; restating lots is the ledger service's
  job, driven by this record.

### Why `cash_in_lieu` has no currency field

The cash is always paid in the security's own settlement currency, which
`SecurityProto.settlement_currency` of `security_id` already holds. A second
currency on the split could disagree with the security. No ruling asked for
one, so it is left out; if a market ever pays cash in lieu in another
currency, an additive `settlement_currency` field can follow, as
`DividendProto` has.

### No maths in ledger-models

The wrappers hold getters and serialization only: no ratio, restatement or
adjustment method. `lm591-proto-comments.sh` fails if a wrapper file names
such maths.

## Alternatives rejected

- **A `SPLIT` transaction type.** It would make every position query apply
  split maths on the fly and mix reference data into a portfolio's ledger.
- **One float ratio field.** A 1-for-3 reverse split is not exact in binary
  or in a finite decimal; two decimal quantities always are.
- **Split-adjusting stored prices.** It loses the traded print and has to be
  redone after every new split.

## Consequences

- Additive only: new file, new message, `ObjectTypeProto` 19. No existing
  field or value changed (`wire-diff.py`, rule `lm591`).
- Data rules such as `from_quantity > 0` and `to_quantity > 0` are deferred
  to a models validator.
