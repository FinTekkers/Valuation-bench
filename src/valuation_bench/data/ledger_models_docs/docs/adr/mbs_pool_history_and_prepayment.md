# ADR: MbsInput pool history, prepayment assumption and WAL

## Status

Accepted (LM-590; Plan LM-354, Option A). Additive on the wire:

- `MbsInput` gains `history` (10, `repeated PoolMonthProto`), `prepayment` (11, `PrepaymentAssumptionProto`), `pass_through_rate` (12), `payment_delay_days` (13, `optional int32`), `program` (14, LM-588's `MbsProgramProto`) and `model_yield` (15). Fields 1, 2 and 20 are unchanged; 16–19 stay free.
- New messages `PoolMonthProto` (`month`, `factor`, `cpr`, `wala`) and `PrepaymentAssumptionProto` (`convention`, `speed`, `source`), and enums `PrepaymentConventionProto` (`PSA`, `CPR`) and `PrepaymentSourceProto` (`DERIVED`, `USER`), each with an `UNKNOWN_*` zero value.
- `MeasureProto.WEIGHTED_AVERAGE_LIFE = 39` (35–38 were taken by LM-585 and LM-584).
- `MarketDataKind` gains `MBS_POOL_HISTORY` and `PREPAYMENT_ASSUMPTION` in every language, and the `mbs` row of `hierarchy.json` `valuation_input_types` requires both.
- A `cprToPsa` helper and a new `forSecurity` overload in Java, Python, Rust and JS.

The `lm590` rule in `scripts/checks/wire-diff.py` allows exactly these wire additions (`test-fixtures/field-changes/lm-590.json`).

**Behaviour change.** Because `mbs` now requires both kinds, the existing `forSecurity` (and `ValuationRequests.typed`) raises `MissingMarketDataError` naming `mbs.history` for an MBS with no pool history. That is the guardrail "nothing falls back to bullet pricing", accepted with Option A. Services that value MBS must call the new overload. See `docs/release-notes/lm-590.md`.

## Context

A service could not describe an agency MBS pool's month-by-month history or its prepayment speed on `MbsInput`, so nothing could ask for a weighted average life. Each service would have had to invent its own fields, units and CPR-to-PSA rule.

## Decision

### Units

**The new rate fields are percentages, like `coupon_rate`** (`BondDetailsProto.coupon_rate`: 6.0 = 6%):

| Field | Unit |
| --- | --- |
| `MbsInput.pass_through_rate` (12) | **percentage** (4.5 = 4.5%) |
| `MbsInput.model_yield` (15) | **percentage** (5.1 = 5.1%), monthly compounded |
| `PoolMonthProto.cpr` (3) | **percentage** (6 = 6% CPR), annualised one-month CPR |
| `PrepaymentAssumptionProto.speed` (2) | PSA: 100 = 100% PSA. CPR: a **percentage** (6 = 6% CPR) |
| `PoolMonthProto.factor` (2) | decimal fraction of original face (0.91 = 91%), like `current_factor` |
| `PoolMonthProto.wala` (4) | months |
| `MbsInput.payment_delay_days` (13) | days after the end of the accrual month |

**`MbsExtensionProto.wac` stays a decimal fraction** (0.045 = 4.5%). It is documented, not converted: changing its unit would redefine an existing field. The same holds for `MbsExtensionProto.pass_through_rate` (5), which is a decimal fraction too.

### Which value valuation uses

Three new fields overlap the security's `mbs_extension`. Valuation reads the `MbsInput` value; the `mbs_extension` value is security master data:

| `MbsInput` (used) | `MbsExtensionProto` (not read for valuation) | Note |
| --- | --- | --- |
| `pass_through_rate` (12), percentage | `pass_through_rate` (5), decimal fraction | Different units: 4.5 here is 0.045 there. |
| `prepayment` (11) | `psa_speed` (9) | `prepayment` overrides it; field 9 keeps its meaning. |
| `program` (14) | `program` (10, LM-588) | The same enum. |

A mismatch between the two is **ignored**: never an error, and never a fallback from one to the other. The caller states the valuation terms on each request; the security master may lag.

`payment_delay_days` is usually the program's `payment_delay_days` from `hierarchy.json` `mbs_program_conventions` (LM-588), but the caller states it: the builder never looks it up.

### No hidden defaults

`history` and `prepayment` are required market data (`MBS_POOL_HISTORY`, `PREPAYMENT_ASSUMPTION`), checked by the existing `checkProductInput` presence rule:

- `MBS_POOL_HISTORY` is present when `mbs.history` has at least one month.
- `PREPAYMENT_ASSUMPTION` is present when `mbs.prepayment` is set, valid or not.

A missing one raises `MissingMarketDataError` naming `mbs.history` or `mbs.prepayment`. Then `checkProductInput` checks the MBS fields and raises `ModelValidationException` / `ModelValidationError` (Rust `ProductInputError::Validation`), one violation per bad field:

| Problem | Field |
| --- | --- |
| a history month with no `month` | `mbs.history[i].month` |
| a history month with no `factor` | `mbs.history[i].factor` |
| `convention` is `UNKNOWN_PREPAYMENT_CONVENTION` | `mbs.prepayment.speed` (a speed has no unit without its convention) |
| `speed` unset | `mbs.prepayment.speed` |
| `source` is `UNKNOWN_PREPAYMENT_SOURCE` | `mbs.prepayment.source` |
| `pass_through_rate` unset | `mbs.pass_through_rate` |
| `payment_delay_days` unset, or negative | `mbs.payment_delay_days` |
| `program` is `UNKNOWN_MBS_PROGRAM` | `mbs.program` |
| neither `clean_price` nor `model_yield`, unless the request asks only for `WEIGHTED_AVERAGE_LIFE` (LM-586) | `mbs.model_yield` |

`payment_delay_days` is `optional int32`, so unset is not 0. Each error maps to `INVALID_ARGUMENT`. Nothing falls back to bullet pricing.

**Price rule:** `clean_price` drives the price measures. `model_yield` is used only when `clean_price` is unset.

**WAL needs no price (LM-586, owner ruling 21 Dec).** `WEIGHTED_AVERAGE_LIFE` is price-independent, so a request that asks for it and nothing else needs neither `clean_price` nor `model_yield`. `checkProductInput` takes the request's measures as an optional second argument (Rust: `check_product_input_for(input, measures)`), and `ValuationRequests.typed` passes its measures. With no measures, or any other measure in the list, the price rule above holds. The MBS builders still check without measures, so a WAL-only caller with no price builds the `MbsInput` itself and passes it to `ValuationRequests.typed`. The `MbsInput.clean_price` comment ("with neither set the request is invalid") is unchanged: LM-586 makes no proto change.

### cprToPsa

PSA is the user-facing convention. CPR is accepted; SMM is internal and never on the wire.

```
PSA = 100 × avgCPR / (6 × min(WALA, 30) / 30)
```

- Sort `history` by `month` and take the latest 3 months.
- `avgCPR` is the mean of their `cpr`. `WALA` is the latest month's `wala`.
- **Ramp convention:** only the latest WALA is used, not each month's own ramp point. At WALA 28–30 this differs slightly from averaging each month's PSA (6% CPR at WALA 29 is 103.448276, not 100). The golden fixture pins the WALA 29 case.
- The result is rounded to 6 decimal places, half-even, from exact integer arithmetic (`500 × ΣCPR / (3 × min(WALA, 30))`), never float or context division, so every language gives the same digits. Trailing zeros are dropped (`100`, not `100.000000`).
- Errors, each the input-error type with the field `history`: fewer than 3 months, a month with no `month`, a duplicate month, a missing or negative `cpr` in the latest 3, a latest `wala` of 0 or less.

`derivedPsa(history)` returns `{PSA, cprToPsa(history), DERIVED}`.

The helper is pure. **The builder never calls it:** callers derive the speed first and pass it in, so a `DERIVED` speed is never silently replaced (Option B was rejected).

| Language | Helper | Error |
| --- | --- | --- |
| Java | `common.models.security.mbs.Prepayment.cprToPsa(List<PoolMonthProto>)`, `derivedPsa(...)` | `ModelValidationException` |
| Python | `fintekkers.wrappers.models.security.prepayment.cpr_to_psa(history)`, `derived_psa(...)` | `ModelValidationError` |
| Rust | `wrappers::models::prepayment::cpr_to_psa(&[PoolMonthProto])`, `derived_psa(...)` | `ProductInputError::Validation` |
| JS | `cprToPsa(history)`, `derivedPsa(...)` from `wrappers/models/security/prepayment` | `ModelValidationError` |

One shared fixture, `test-fixtures/prepayment/cpr-to-psa.json`, drives the same cases in all four languages, and each runner checks it ran every case.

### The forSecurity overload

| Language | Signature |
| --- | --- |
| Java | `ProductInputs.forSecurity(SecurityProto, PriceProto, MarketData, List<PoolMonthProto> history, PrepaymentAssumptionProto prepayment, MbsTerms terms)` |
| Python | `for_security_mbs(security, price, market_data, history, prepayment, terms, *, price_side=PriceSide.MID)` |
| Rust | `for_security_mbs(&SecurityProto, &PriceProto, &MarketData, &[PoolMonthProto], Option<&PrepaymentAssumptionProto>, &MbsTerms)` |
| JS | `forSecurity(security, price, marketData, mbs?: MbsInputs)`, with `MbsInputs = { history, prepayment?, terms }` |

`MbsTerms` holds the four scalar fields (12–15). The overload builds what the old one builds, copies `history`, `prepayment` and the terms onto `MbsInput` as they are, then runs `checkProductInput`. A security the `mbs` input type does not value is a validation error on `product_input.mbs`. The old overload's signature is unchanged in every language. Python forwards `price_side`, as the old overload does; the other languages' builders have no price side. Python's `ValuationService.run_valuation` gains a keyword `mbs` (`MbsInputs`) that routes to `for_security_mbs`; no other language's service wrapper calls `forSecurity` for MBS.

### WEIGHTED_AVERAGE_LIFE

`WAL = Σ t_i × P_i / Σ P_i` in years, where `P_i` is the scheduled plus prepaid principal of month i projected at `MbsInput.prepayment`, and `t_i` is ACT/365 years from settlement to payment date i, including `payment_delay_days`. The `measure.proto` comment is the spec.

**Amended by LM-595: the time basis is the month grid.** `t_k = (w + k − 1) / 12` years, where `w` is the fraction of a month from settlement to the first payment date on the pool's day count, measured to the delayed first payment date (it includes `payment_delay_days`). Payment k falls k − 1 whole months after the first. This matches the approved golden cases (`ledger-models-protos/fixtures/mbs_risk_golden_cases.json`) and the monthly grid the MBS effective `MODIFIED_DURATION`, `CONVEXITY` and `DV01` discount on. WAL is price-independent: no yield or price enters. Nothing computed WAL under the ACT/365 wording, so no consumer's numbers change.

The catalog lists it for `MORTGAGE_BACKED` with `implemented: false` and `depends_on` `SECURITY_TERMS`, `MBS_POOL_HISTORY` and `PREPAYMENT_ASSUMPTION`. Until the MBS engine ships (VS-71) valuation-service returns it absent, never a bullet value.

### MBS lots and ADJUSTED_COST_BASIS

`MbsInput.cost_basis` lots are accepted: the `CostBasisInput` comment no longer says MBS has no `ADJUSTED_COST_BASIS`. **`ADJUSTED_COST_BASIS.applies_to` still omits `MORTGAGE_BACKED`:** listing it now would advertise a value only the bullet bond engine computes, which breaks the no-bullet-fallback guardrail. VS-71 adds it when the MBS engine computes cost basis on the factor-adjusted face.

## Consequences

- One typed description of a pool, in four languages, with no key/value bags and one `MbsInput`.
- Existing MBS `forSecurity` calls fail with `MissingMarketDataError` until the caller passes pool data. The Deploy tag waits for the valuation-service and ledger-service follow-ups.
- Rollback after release: set the `mbs` `requires` back to `[]` in `hierarchy.json`. The wire fields stay; if they are ever removed, they are `reserved`, never reused.
