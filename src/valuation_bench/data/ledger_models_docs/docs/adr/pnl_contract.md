# ADR: The P&L contract: realised P&L, the price used and typed position warnings

## Status

Accepted (LM-585; Plan LM-358, Option A), amended 21 Dec 2026: `price_used` removed (see "Amendment, 21 Dec 2026"), warnings moved onto the position (see "Amendment, 21 Dec 2026 (2)"), and the P&L spec restated for ledger-service: views, staleness and closed positions, with `ErrorCode.FRN_NO_FIXING = 9` (see "Amendment, 21 Dec 2026 (3)"), and a Java realised P&L helper (see "Amendment, 21 Dec 2026 (4)"). As first merged, additive only:

- `MeasureProto.REALIZED_PROFIT_LOSS`, at the next free number when LM-585 merges (35 today; 31 is reserved and 32 is `TAX_PROFIT_LOSS`).
- New message `PriceUsedProto` and `PositionProto.price_used = 23`.
- New message `PositionWarningProto` and `WarningProto.position_warning = 3`.
- `ErrorCode` `STALE_PRICE = 4`, `NO_PRICE = 5`, `ZERO_COST = 6`, `UNSUPPORTED_IN_VIEW = 7` and `TIPS_NO_CPI = 8`.

No value or field is renumbered, renamed or removed, and no existing measure changes meaning. `scripts/checks/wire-diff.py` rule `lm585` allows exactly these additions (`test-fixtures/field-changes/lm-585.json`); it matches `REALIZED_PROFIT_LOSS` by name at any number that was free and not reserved. `scripts/checks/test.sh` runs `wire-diff.py` against the merge base and against the latest `v*` release tag.

## Context

Positions carried unrealised P&L only. A consumer could not see realised gains on sales, which price a P&L used, or why a P&L measure was blank. The `LS-131` rulings settled what ledger-service computes and how. This item writes them into the contract once, for every service and language. ledger-service fills the new fields in a later item; ledger-models only carries them.

## Decision

The `measure.proto`, `position.proto` and `error.proto` comments are the spec. In short:

### `REALIZED_PROFIT_LOSS`

- **Clean FIFO.** Each sale is matched first in, first out against the lots; the measure is the sum of (sale clean price − lot clean price) × matched quantity, with prices per 100 face for bonds and per share for equities.
- **Clean, unlike `PROFIT_LOSS`.** `PROFIT_LOSS` for Bond, TIPS and FRN is full market value − full cost (LM-519): accrued interest is on both sides. Realised P&L leaves accrued interest out on both sides. This difference is deliberate, not a mistake: accrued paid or received on a trade is income, not part of the gain on the sale.
- **TIPS includes accretion.** Each side is scaled by the index ratio at its own settlement date, so the inflation accretion on the matched principal is in the result.
- **No sales: `0`**, a computed value, not absent.
- **Fully closed position (quantity 0 because sales relieved all its lots): reported in the `TRANSACTION` view, never absent there.** The value is the formula above over the position's sales. This replaces LM-585's zero-quantity rule (absent, with no warning); LM-585 flag 1 is closed. See "Amendment, 21 Dec 2026 (3)" and "(4)".
- **`TAX_LOT` view: absent**, with an `UNSUPPORTED_IN_VIEW` warning naming the position and the measure. Realised P&L is defined in the `TRANSACTION` view only.
- Catalog: `display_name` `Realized P&L`, `computed_by: ledger-service`, `implemented: false` until ledger-service computes it. `MeasureSupport` answers `NOT_IMPLEMENTED` wherever `PROFIT_LOSS` applies.

### `UNADJUSTED_COST_BASIS` per view

In the `TAX_LOT` view it is the lot's clean price (`TaxLotProto.price`). In the `TRANSACTION` view it is the quantity-weighted average over the open lots (LM-572's rule, including its +100/−100 case). Units are per product: % of par for bonds, dollar price for equities. The comment keeps one units line.

### Amendment, 21 Dec 2026: no `price_used`

Owner ruling (recorded in Plan LS-131): `PriceUsedProto` and `PositionProto.price_used = 23` are removed before anything wrote them, and tag 23 and the name `price_used` are reserved. They duplicated the price model. The price behind a position's measures is the `FieldProto.PRICE` entry in `PositionProto.fields` (a `PriceProto`: `price`, `price_source`, `as_of`, and `bid`/`ask` when those were used), the way tax lots carry `Field.PRICE`; the position's valuation date is its `FieldProto.AS_OF` field. Both are returned only when the query asks for them in `QueryPositionRequestProto.fields`. `STALE_PRICE` means the `PRICE` field's `as_of` date is before the position's `AS_OF` date; `NO_PRICE` means there is no price, and the position has no `PRICE` field. `wire-diff.py` rule `price_used_removal` allows exactly this removal (`test-fixtures/removed-fields/price-used.json`). The section below is LM-585's original text, kept for the record.

### Amendment, 21 Dec 2026 (2): warnings on the position

Owner ruling (recorded in ledger-service issue #131, Plan LS-131): a P&L warning is attached to the position it is about, not to the response by index. `WarningProto.position_warning = 3` and `PositionWarningProto` are removed before anything wrote them, and tag 3 and the name `position_warning` are reserved on `WarningProto`. In their place:

```proto
// position.proto
repeated fintekkers.requests.util.errors.WarningProto warnings = 25;   // on PositionProto
// error.proto
fintekkers.models.position.MeasureProto measure = 4;                   // on WarningProto
```

Each warning is a `WarningProto` in the position's `warnings`, with `measure` set to the measure it is about; `measure` is unset when the warning is about the whole position (e.g. `NO_PRICE`), and on warnings not attached to a position. `ErrorCode` `STALE_PRICE` to `TIPS_NO_CPI` (4 to 8) keep their numbers and meanings; they now appear on `PositionProto.warnings`, not in `QueryPositionResponseProto.errors_or_warnings`. A position with no warning has an empty list.

- Why: `position_index` tied a warning to the positions of one streamed message, so a consumer had to resolve it before buffering or re-ordering. On the position, the warning travels with the row.
- `position.proto` now imports `error.proto`. The error types (`ErrorCode`, `WarningProto` and the other messages in `requests/util/errors`) are shared by models and requests and will be moved out of `requests/` later; for now only comments say so. There is no cycle: `error.proto` imports `measure.proto`, which imports nothing.
- `wire-diff.py` rule `position_warnings_on_position` allows exactly this change (`test-fixtures/field-changes/position-warnings-on-position.json`): the two additions, and the removal of `position_warning` only with both reservations, with `PositionWarningProto` and its two fields.
- Rust consumers that build `WarningProto` or `PositionProto` with a full struct literal need `..Default::default()`.

The "Warnings" section below is LM-585's original text, kept for the record.

### Amendment, 21 Dec 2026 (3): views, staleness and closed positions

LM-621 (filed by Plan LS-131) restates the P&L spec in one place for ledger-service. The `measure.proto` comments on `PROFIT_LOSS`, `PROFIT_LOSS_PERCENT` and `REALIZED_PROFIT_LOSS`, the `ErrorCode.STALE_PRICE` comment and the `FieldProto.PRICE` comment are the spec; this section records the decisions and the worked numbers. Only comments, docs and the catalog change, plus one enum value, `ErrorCode.FRN_NO_FIXING = 9`. No field is added, renumbered or removed. Units are as LM-336 and LM-519 define them.

**One spec, one calculator.** ledger-service computes P&L. valuation-service's `PROFIT_LOSS` and `PROFIT_LOSS_PERCENT` are deprecated. They stay, and the catalog keeps `computed_by: valuation-service`, until LM-622 moves them after LS-281 deploys (owner ruling, 21 Dec: flipping them early blanked production P&L on LM-585). Each catalog entry carries `"deprecated": {"replaced_by": "ledger-service", "until": "LM-622"}`. The catalog `_doc` defines the key. `REALIZED_PROFIT_LOSS` stays `computed_by: ledger-service`. So the "Catalog labels and `computed_by`" section below no longer describes `computed_by`: since 20 Dec both entries read `valuation-service`. **LM-622 (21 Dec)** made that move once ledger-service computed P&L in both views (LS-280, LS-281) and `REALIZED_PROFIT_LOSS` (LS-282), deployed: valuation-service's `PROFIT_LOSS` and `PROFIT_LOSS_PERCENT` are retired, both entries read `computed_by: ledger-service` with no `deprecated` key, and `REALIZED_PROFIT_LOSS` is `implemented: true`. When a value cannot be computed, the measure is absent with a typed warning. It is never 0 or a dummy value.

**Views.**

| View | `PROFIT_LOSS` cost side | `PROFIT_LOSS_PERCENT` denominator |
| --- | --- | --- |
| `TAX_LOT` | the lot's full cost | the lot's full cost |
| `TRANSACTION` | Σ full cost of the open lots | Σ full cost of the open lots |

Σ full cost of the open lots equals the average full cost, weighted by open quantity, × the open quantity. So a `TRANSACTION` P&L is the sum of its `TAX_LOT` P&Ls. The percent is supported in both views.

**Staleness.** `STALE_PRICE` is on the position when the `PRICE` field's `as_of` is more than N business days before the position's `AS_OF`. The count covers the business days d with `PRICE.as_of` < d ≤ `AS_OF`, where a business day is any weekday, Monday to Friday, with no holiday calendar (owner ruling, 21 Dec 2026). The value is still computed at that price.

| `hierarchy.json` node (and every product under it) | N |
| --- | --- |
| `STOCK` (equity) | 3 |
| `GOV_BOND`, `CREDIT_BOND` (bond, TIPS, `TREASURY_FRN`) | 5 |
| `CASH_INSTRUMENT` | never stale |
| any other product | not applicable: P&L does not apply to it |

A price exactly N business days back is not stale. A price dated after `AS_OF` is not stale either. MBS: `MORTGAGE_BACKED` sits under `STRUCTURED_BOND`, not `GOV_BOND` or `CREDIT_BOND`. It stays out of every P&L `applies_to` until Plan LM-354, and it gets N = 5 when LM-354 adds it.

**Closed positions (closes LM-585 flag 1).** A fully closed position (open quantity 0) reports `REALIZED_PROFIT_LOSS` in `TRANSACTION`. The value is the clean FIFO sum over its sales, and it is not absent. This replaces LM-585's zero-quantity rule (absent, with no warning). Its unrealised P&L is also stated:
- `PROFIT_LOSS` is 0, a computed value: there is no market value and no open cost. The "no lots" absent case does not apply to a closed position.
- `PROFIT_LOSS_PERCENT` is absent, with `ZERO_COST`, because its denominator is 0.

The closed position has no lots, so the `TAX_LOT` view has no row for it. `REALIZED_PROFIT_LOSS` in `TAX_LOT` stays absent, with `UNSUPPORTED_IN_VIEW`.

**`FRN_NO_FIXING = 9`.** When a reference-rate fixing that an FRN P&L measure needs is missing (`FrnInput.fixings` has no fixing for a lot's purchase accrual period), that measure is absent. One `FRN_NO_FIXING` warning goes on `PositionProto.warnings`, with `measure` set to the measure. Before, the measure was absent with no typed warning. The value mirrors `TIPS_NO_CPI = 8`. `wire-diff.py` rule `lm621` allows exactly this value (`test-fixtures/field-changes/lm-621.json`).

| Code | Means | The measure |
| --- | --- | --- |
| `FRN_NO_FIXING` | A fixing an FRN P&L measure needs is missing | Absent |

**`FieldProto.PRICE`.** When requested in a position's `fields`, it carries the market `PriceProto` used for valuation. It is output only. Its own `as_of` is the price date. `AS_OF` stays the position's as-of date.

#### Quant golden cases

These are the oracle for ledger-service (LS-281) and LM-622. Equity keeps the arithmetic plain: there is no accrued interest, so full cost is price × quantity. Percents are rounded to 7 decimal places here only.

1. **Views.** Lot A is 100 sh @ 50 (full cost 5,000). Lot B is 100 sh @ 60 (full cost 6,000). The price is 58.
   - `TAX_LOT` A: 5,800 − 5,000 = **+800**. Percent 800 / 5,000 = **0.16**.
   - `TAX_LOT` B: 5,800 − 6,000 = **−200**. Percent −200 / 6,000 = **−0.0333333**.
   - `TRANSACTION`: Σ full cost = 5,000 + 6,000 = 11,000 = average 55 × 200. MV = 58 × 200 = 11,600. P&L = **+600**. Percent 600 / 11,000 = **0.0545455**.
   - Check: `TAX_LOT` A + B = 800 − 200 = 600 = `TRANSACTION`.
2. **Partial close.** From case 1, sell 100 @ 58. FIFO closes lot A.
   - `REALIZED_PROFIT_LOSS` = (58 − 50) × 100 = **+800**.
   - Only lot B is open. `TRANSACTION` Σ full cost = 6,000, MV = 5,800, `PROFIT_LOSS` = **−200**, percent **−0.0333333**.
3. **Staleness, equity (N = 3).** Position `AS_OF` is Thu 2026-12-17.
   - A price `as_of` Mon 12-14 is 3 business days back (15, 16, 17). **Not stale.**
   - A price `as_of` Fri 12-11 is 4 business days back (14, 15, 16, 17). **Stale.**
4. **Staleness, bond (N = 5).** Position `AS_OF` is Mon 2026-11-30. Thu 11-26 (Thanksgiving) counts: holidays are not skipped.
   - A price `as_of` Mon 11-23 is 5 business days back (24, 25, 26, 27, 30). **Not stale.**
   - A price `as_of` Fri 11-20 is 6 business days back (23, 24, 25, 26, 27, 30). **Stale.**
5. **Cash.** A price `as_of` 30 days back is **never stale**. There is no warning.
6. **Closed position.** Buy 100 @ 50, then sell 100 @ 58. The open quantity is 0.
   - In `TRANSACTION`, `REALIZED_PROFIT_LOSS` = **+800**, `PROFIT_LOSS` = **0**, and `PROFIT_LOSS_PERCENT` is absent with `ZERO_COST`.
   - In `TAX_LOT`, `REALIZED_PROFIT_LOSS` is absent with `UNSUPPORTED_IN_VIEW` (unchanged).
7. **FRN.** One lot's purchase accrual period has no fixing in `FrnInput.fixings`. `PROFIT_LOSS` is absent. There is one `FRN_NO_FIXING` warning, whose `measure` is `PROFIT_LOSS`.

### Amendment, 21 Dec 2026 (4): closed positions never absent, and the Java helper (LM-623)

LM-623 restates the closed-position rule from amendment (3) in the words its metric needs: a position whose quantity is 0 because sales relieved all its lots reports its `REALIZED_PROFIT_LOSS` in the `TRANSACTION` view, by the clean FIFO formula, and the measure is never absent there. The `measure.proto` comment and the catalog's `model_assumptions` say so, in one wording. `PROFIT_LOSS`, `PROFIT_LOSS_PERCENT` and the `TAX_LOT` rule are unchanged. No field, enum value or message is added, renamed or renumbered.

ledger-models also ships one helper, in Java only, for callers that have already matched sales to lots FIFO: `common.models.taxLot.RealizedProfitLoss`. Its only caller is ledger-service (LS-282), which is Java, so there are no Python, Rust or JS ports.

- `RealizedProfitLoss.of(entries, basis)` returns Σ (sale/d − lot/d) × qty, with d = 100 for `PriceBasis.PER_100_FACE` (bonds) and d = 1 for `PriceBasis.PER_UNIT` (equities). The caller picks the basis.
- `RealizedProfitLoss.ofTips(entries, baseCpi, cpiU)` uses d = 100 and scales each side by the IndexRatio at that side's own settlement date, by the rule valuation-service uses for `PROFIT_LOSS` (the `REFERENCE_CPI` and `INDEX_RATIO` comments; `docs/adr/inflation_index_input.md`, amendment LM-405): `RefCPI = CPI(m-3) + (d - 1) / days_in_month × (CPI(m-2) - CPI(m-3))`, rounded to 5 decimals (half up), then `IndexRatio = RefCPI / baseCpi`, rounded to 5 decimals (half up) and not floored. The sum itself is not rounded.
- The helper does no lot selection or matching. It sums the entries as given. An empty list gives exactly 0.
- A missing CPI-U month throws `MissingCpiError` (a `MissingMarketDataError` with kind `CPI_U` on field `tips.cpi`), naming the month and the side (sale or lot). Every month is checked before any sum, and there is no fallback to 0, the clean price or a nearby month. The helper does not apply the Appendix B unpublished-month fill: a caller that needs it passes the filled index as that month's reading. ledger-service maps the error to `TIPS_NO_CPI`.

This narrows the "No helper in ledger-models" decision in `docs/adr/inflation_index_input.md`: it adds one Java-only copy of the reference-CPI rule, which is not public API (the reference-CPI function is package-private). That ADR is not edited. The rule stays specified once, in the `REFERENCE_CPI` and `INDEX_RATIO` comments; parity with valuation-service rests on that formula and on the TIPS golden test in `RealizedProfitLossTest`.

### `PositionProto.price_used`

```proto
message PriceUsedProto {
  fintekkers.models.util.DecimalValueProto price = 1;          // clean, per product units
  fintekkers.models.util.LocalDateProto business_date = 2;
  fintekkers.models.price.PriceSourceProto source = 3;
}
```

The price the position's P&L measures were valued at, its business date and its source. Unset when no price was found (`NO_PRICE`). `source` reuses `PriceSourceProto`, so there is one vocabulary for where a price came from.

### Warnings

```proto
message PositionWarningProto {
  int32 position_index = 1;
  fintekkers.models.position.MeasureProto measure = 2;
}
// WarningProto.position_warning = 3
```

Warnings reach consumers through the existing `QueryPositionResponseProto.errors_or_warnings` (`SummaryProto.warnings`); that message does not change. There is **one warning per position and measure**: a position with no price gets one `NO_PRICE` warning for `PROFIT_LOSS` and another for `PROFIT_LOSS_PERCENT`.

| Code | Means | The measure |
| --- | --- | --- |
| `STALE_PRICE` | The price is for a business date before the valuation date | **Kept**, computed at `price_used` |
| `NO_PRICE` | No price was found | Absent; `price_used` unset |
| `ZERO_COST` | The cost is zero | `PROFIT_LOSS_PERCENT` absent |
| `UNSUPPORTED_IN_VIEW` | The measure is not defined in the view | Absent (e.g. `REALIZED_PROFIT_LOSS` in `TAX_LOT`) |
| `TIPS_NO_CPI` | A needed CPI-U month is missing | The TIPS measure is absent |

`position_index` indexes `QueryPositionResponseProto.positions` **in the same streamed response message only**. It is not stable across messages: a consumer must resolve each warning against the message it arrived in and must not buffer warnings to apply to another message of the stream.

### Catalog labels and `computed_by`

`PROFIT_LOSS` displays as `Unrealized P&L` and `PROFIT_LOSS_PERCENT` as `P&L %`. Both are now `computed_by: ledger-service`, recording `LS-131`; their formulas and meaning are unchanged. Because `ProductInputs.measuresForInputType` lists only `computed_by: valuation-service` measures, it no longer lists them for any input type (`test-fixtures/catalog/measures-for-input-type.json`). valuation-service leaves a measure that is in no input type's list to its engine, unchanged.

### Maturity and coupon income (LM-668)

`MATURITY_PROFIT_LOSS = 40` (par minus clean cost on lots closed by `MATURATION`) and `COUPON_INCOME = 41` (coupons received, net of the accrued interest paid on closed lots and plus the accrued received on sales) sit beside the P&L measures here. Neither is ever folded into `PROFIT_LOSS` or `REALIZED_PROFIT_LOSS`, and nothing above changes. With them, `COUPON_INCOME + PROFIT_LOSS + REALIZED_PROFIT_LOSS + MATURITY_PROFIT_LOSS` is a position's total return, as long as `COUPON_INCOME` uses exactly `PROFIT_LOSS`'s accrued interest. See `docs/adr/maturity_and_coupon_income_measures.md`.

### Dividend income (LM-676)

`DIVIDEND_INCOME = 42` is every cash dividend credited, return of capital included. It is never folded into `PROFIT_LOSS` or `REALIZED_PROFIT_LOSS`. Total return = `PROFIT_LOSS` + `REALIZED_PROFIT_LOSS` + `MATURITY_PROFIT_LOSS` + `COUPON_INCOME` + `DIVIDEND_INCOME`. A dividend's tax split never changes it: return of capital lowers `ADJUSTED_COST_BASIS` (and so `TAX_PROFIT_LOSS`) only. See `docs/adr/dividend.md`.

## Consequences

- `error.proto` now imports `measure.proto`. `summary.proto` imports `error.proto`, so every response transitively pulls in `measure.proto`. That is harmless: `measure.proto` is a leaf file with one enum and no imports, so there is no cycle.
- The P&L `ErrorCode` values are shared by every service, but their comments say they apply on position responses.
- Rust consumers that build `WarningProto` or `PositionProto` with a full struct literal need `..Default::default()` (prost adds the new field to the struct). Java, Python and JS builders are unaffected.
- Old messages read the new fields as unset or `0`. Older readers see the new fields as unknown.

## Alternatives considered

- **B: `price_used` as a full `PriceProto`.** Rejected: it would put `PriceProto`'s identity (`uuid`, `is_link`) and lazy hydration on every position, and set a new `business_date` beside `as_of` on a message every price consumer uses. A P&L reading does not need either.
- **C: a `oneof` warning subject with a list of measures.** Rejected: consumers would have to search a list to learn whether a measure is absent, generated `oneof` APIs differ most across the four languages, and no consumer has asked for other subjects.
