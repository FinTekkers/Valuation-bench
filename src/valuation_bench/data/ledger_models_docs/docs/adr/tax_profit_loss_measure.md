# ADR: TAX_PROFIT_LOSS, unrealised P&L for tax against the adjusted basis

## Status

Accepted (LM-540; owner request of 4 Dec 2026). Additive only: `MeasureProto.TAX_PROFIT_LOSS = 32`. No value is renumbered, renamed or removed; 31 stays reserved. `PROFIT_LOSS` and `ADJUSTED_COST_BASIS` keep their meaning, formula and catalog entries. The measure ships `implemented: false` in every catalog copy; VS-195 computes it and flips the flag.

## Context

FinTekkers has one P&L, `PROFIT_LOSS`: basic (economic) P&L, full market value minus full cost, against what was paid (LM-519). A holder of a discount or premium bond also needs the tax view: the gain against the **adjusted** cost basis. The adjusted-basis rules already exist in `ADJUSTED_COST_BASIS` (LM-364, LM-536): premium amortised, OID and elected market discount accreted, TIPS inflation accretion, equities equal to `UNADJUSTED_COST_BASIS`.

## Decision

`TAX_PROFIT_LOSS` is the unrealised gain or loss for tax if the position were sold at the valuation date. The `measure.proto` comment is the spec; the catalog entry mirrors it.

- **Formula**, over the open lots i: `MarketSide = Σ clean_price / d × face_i [× IndexRatio for TIPS]`, `CostSide = Σ acb_i / d × face_i`, `TaxProfitLoss = MarketSide − CostSide`. `acb_i` is the per-lot term that `ADJUSTED_COST_BASIS` quantity-weights (TIPS: nominal; equities: `UNADJUSTED_COST_BASIS`). `d` is 100 for bonds and 1 for equities. Dollars, signed like `PROFIT_LOSS`.
- **Clean on both sides.** Accrued interest is excluded from the market and the cost side. Purchased accrued offsets the first coupon as income, not basis. `PROFIT_LOSS` is the opposite: accrued is included on both sides.
- **Equities** equal `PROFIT_LOSS`, because their adjusted basis equals `UNADJUSTED_COST_BASIS`.
- **Unrealised only.** Realised gains on actual sales are out of scope: no sale-lot input, field or measure is added.
- **Worked example.** A discount bond bought at 90, now 95 clean, ACB 93: `PROFIT_LOSS` reflects 95 − 90 plus the accrued effect; `TAX_PROFIT_LOSS` = 95 − 93 = **+2 per 100** (+2,000.00 on 100,000 face).

### Spec by reference to ADJUSTED_COST_BASIS

Inputs, absent cases and applicability are **exactly those of `ADJUSTED_COST_BASIS`**, plus the market clean price. The comment points there instead of copying the rules: LM-536 showed the ACB rules change, and two copies would drift. Wherever `ADJUSTED_COST_BASIS` is absent (no lots, a missing CPI-U month or fixing) `TAX_PROFIT_LOSS` is absent with an issue, never 0.

JSON cannot reference, so the catalog entry still copies `applies_to` and names the inputs in `description`. `test_lm540_tax_profit_loss.py` pins `applies_to` to `ADJUSTED_COST_BASIS`'s in every copy, and `depends_on` to a superset of its dependencies.

The catalog schema has no `inputs` key. The inputs go in `description` (lots in `CostBasisInput`, elections, CPI-U months, fixings, security terms, clean price) and `depends_on`; the schema is unchanged.

### Rounding (new project rule)

The item text gives no rounding rule. This ADR adopts the `PROFIT_LOSS` project rule: each side is rounded to cents after the sum over lots, and `TaxProfitLoss` is the difference of the rounded sides. TIPS uses `INDEX_RATIO` as already rounded to 5 decimals (half up) under 31 CFR 356 Appendix B, and the ratio is not rounded further. It is stated in the proto comment and the catalog so valuation-service (VS-195) has one rule; the owner confirms it at review.

### Why 32

`MeasureProto` ends at `INFLATION_COMPENSATION = 30`; 31 is reserved (LM-514) and is never reused. 6 is an unused gap mid-enum, but filling a gap is the riskier choice; 32 is plainly never used.

### Why implemented: false

The catalog ran ahead of valuation-service before (3 Dec): a measure marked implemented that no service computes reads as a bug to consumers. `measure_support` therefore answers `NOT_IMPLEMENTED` for `TAX_PROFIT_LOSS` on every leaf `ADJUSTED_COST_BASIS` applies to, `NOT_APPLICABLE` on every other leaf (applies_to is checked before implemented), and `SUPPORTED` on none. No wrapper code changes: `measure_support` reads the catalog alone.

## Alternatives rejected

- **Self-contained spec** (copy every ACB input and absent case into the new comment): two copies of the ACB rules that each future ACB change must edit.
- **A derived-measure catalog field** (e.g. `inputs_from`): changes the catalog schema and `measure_support` in four languages for one measure.

## Consequences

- Consumers can request `TAX_PROFIT_LOSS` once they raise their ledger-models minimum; until VS-195 it is not implemented.
- After release, 32 is never deleted or reused. A withdrawal follows LM-514: remove the value and reserve both its number and name.

## Addendum (2026-12-04): LM-543 sets implemented: true

LM-543 flips `TAX_PROFIT_LOSS` to `"implemented": true` so valuation-service (VS-195) computes it. `measure_support` now answers `SUPPORTED` on exactly the 14 leaves where `ADJUSTED_COST_BASIS` is supported, `NOT_APPLICABLE` on every other leaf. The flag is the only change: the formula, absent rules, `applies_to` and proto comment stay as above. The model assumption "Not computed yet: valuation-service computes it from VS-195" is kept as LM-540 wrote it; a follow-up item can reword it.
