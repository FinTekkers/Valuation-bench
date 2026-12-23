# ADR: Optional yield input on BondInput (price from yield)

## Status

Accepted (LM-571; amends LM-400 for `BondInput`). Additive wire change: `BondInput` gains `optional fintekkers.models.util.DecimalValueProto yield_to_maturity = 3`. The valuation service solves the price in [VS-217](https://shoreward.ai/horizon/vs-217), which builds on this release.

## Context

A client could price a fixed-coupon bond only by sending `clean_price`. Under LM-400, `CLEAN_PRICE` is an input, never computed. Callers that hold a yield, such as the Valuation Bench, had to solve the price themselves, outside FinTekkers.

## Decision

### The field

- `BondInput.yield_to_maturity` (3). Field 3 had never been used on `BondInput` (it uses 1, 2, 10, 20 and 30) and nothing was reserved.
- **Units:** decimal, 0-1 scale (`0.06` = 6.00% annual): the units of the `YIELD_TO_MATURITY` measure. `clean_price` is a percentage of par; the yield is not. Send `0.06`, never `6`.
- Named `yield_to_maturity`, not `yield`: `yield` is a Python keyword, so `msg.yield` would not parse.
- Flat and `optional`, like `TipsInput.assumed_inflation_rate`. **Unset is not 0**: a zero yield is a real input. Every language reports presence: `hasYieldToMaturity()` in Java and JS, `HasField("yield_to_maturity")` in Python, `Option::None` in Rust.

### What the server does with it

The proto comment on `BondInput.yield_to_maturity` and the `CLEAN_PRICE` text in `measure.proto` and `measures.json` are the spec.

- **A yield with no `clean_price`:** the server solves the clean price from the yield. `CLEAN_PRICE`, `DIRTY_PRICE`, `ACCRUED_INTEREST` and the risk measures (`MACAULAY_DURATION`, `MODIFIED_DURATION`, `DV01`, `CONVEXITY`) use that solved price, as does every other price-dependent measure (those whose catalog `depends_on` reaches `CLEAN_PRICE`, such as `MARKET_VALUE` and `CURRENT_YIELD`). `YIELD_TO_MATURITY` returns the input yield.
- **Accrued interest is unchanged.** `ACCRUED_INTEREST` does not depend on price; it is computed as before. It is the gap between the solved clean price and the dirty price.
- **Both `clean_price` and `yield_to_maturity` set:** `INVALID_ARGUMENT`. Neither one wins.
- **Neither set:** unchanged. Price-dependent measures fail as they do today.
- A price or a yield is required only for price-dependent measures. This reuses the optional-price wording of `TipsInput.clean_price`.

### `yield_convention` (30) governs both directions

There is no second convention field. `COMPOUNDED` inverts the `YIELD_TO_MATURITY` equation (`w = DSC/E`). `STREET` inverts the MSRB Rule G-33 final-period formula, for the `CORP_BOND` and `AGENCY` bonds it applies to (see [yield_convention.md](yield_convention.md)). Other bonds stay `COMPOUNDED`, as before.

### Where the both-set rule lives

The rule is about the data itself, so it lives in the shared validator ("Models first", rule 2). `check_product_input` / `checkProductInput` in Python, Java, Rust and JS rejects a `BondInput` with both fields present, with one field-level violation:

- `field`: `product_input.bond.yield_to_maturity`
- `object_id`: the security UUID
- `message`: `clean_price and yield_to_maturity are both set; send one`

It is a validation error (`ModelValidationError`, `ModelValidationException`, `ProductInputError::Validation`), never a market-data or state error, so a service maps it to `INVALID_ARGUMENT`. Presence decides, not value: a zero price with a zero yield is still rejected. The `for_security` builders never set the yield, so their output is unchanged.

**Callers that skip the builder must still call the validator.** The valuation service must run `check_product_input` (or the same rule) on every incoming request, and map the violation to `INVALID_ARGUMENT`. The gRPC status mapping stays in the service.

### By design: TIPS, FRN and MBS accept no yield_to_maturity

`TipsInput`, `FrnInput` and `MbsInput` gain no field. Each header says it accepts no `yield_to_maturity` input: `BondInput.yield_to_maturity` has no counterpart there. `TipsInput` and `FrnInput` are priced from `clean_price` only. `MbsInput` keeps LM-590's `model_yield` (15), a monthly-compounded cash-flow yield in percent, used only when `clean_price` is unset; it is not a `YIELD_TO_MATURITY` input and this item does not change it. A TIPS real yield, an FRN discount margin and an MBS prepayment-dependent yield each need their own model; none is a plain inversion of `YIELD_TO_MATURITY`.

### Catalog

Only the `CLEAN_PRICE` `description` changes, in all five `measures.json` copies. `computed_by` stays `"input"`, `depends_on` stays `[]` and `implemented` stays `false`: the solver ships in VS-217, which flips them.

## Options rejected

- **The rule enforced only in the valuation service.** Every other consumer would have to copy it, which "Models first" forbids for data rules.
- **A typed `BondYieldInput` message** holding the value. It adds a level of nesting for one number, and it invites a convention field inside the message, which would be a second convention.
- **A `oneof` of `clean_price` and the yield.** It would move `clean_price` (2) into a `oneof`, which this item's guardrail forbids. It would also make the last one set silently win, instead of rejecting both.
- **The name `yield`.** A Python keyword.

## Golden cases

The approved cases live in `test-fixtures/golden/lm-571.json`. Here they run through a test-only spec oracle (`ledger-models-python/test/golden/lm571_spec_oracle.py`) that mirrors the proto comments; it is never exported, and the proto text decides any disagreement. VS-217 reuses the fixture against the real engine, together with two end-to-end tests: a yield-only request returns `CLEAN_PRICE` within the golden tolerance, and a both-set request returns `INVALID_ARGUMENT`.

The case `final-period-simple-interest-clean` was removed by owner ruling (18 Dec). It expects a Treasury final-period simple-interest rule (clean 101.0322284) that this contract does not define. It moves to LM-579, which adds that rule.

## Consequences

- `wire-diff.py` rule `lm571` allows exactly this addition (`test-fixtures/field-changes/lm-571.json`).
- An old server ignores field 3, so a yield-only request to it gets the same "no price" errors as today.
- Rust: prost adds `yield_to_maturity: Option<DecimalValueProto>` to `BondInput`. A struct literal that names every field without `..Default::default()` stops compiling when a consumer raises its minimum ledger-models version.
- Rollback after a release: never renumber or reuse field 3. Deprecate it, or remove it and reserve `3` and `"yield_to_maturity"`.

## Related

- [yield_convention.md](yield_convention.md): `COMPOUNDED` and `STREET`.
- [tips_assumed_inflation_rate.md](tips_assumed_inflation_rate.md): the flat `optional` decimal pattern.
- [product_input_builders.md](product_input_builders.md): `check_product_input`.
