# ADR: ADJUSTED_COST_BASIS for TBILL, STRIPS, SOFR / FED_FUNDS FRNs and equities

## Status

Accepted (LM-536, filed by plan VS-146; owner ruling on equities of 29 Oct 2026). Additive only: `ProductTypeProto.FED_FUNDS_SERIES = 37` and `AmortisationElectionsProto.short_term_discount_accrual = 13`. No field or value is renumbered, renamed or removed. `EquityInput` gains no field. The rules already written for fixed-rate bonds, TIPS and the Treasury FRN (VS-121, VS-122, VS-123, VS-128) keep their text; the new rules are added beside them.

## Context

The `ADJUSTED_COST_BASIS` comment in `measure.proto` is the spec for tax amortised cost (`amortisation_elections.md`). It covered fixed-rate bonds, TIPS and the Treasury FRN, and said `Other indices (e.g. SOFR): not defined yet`. It had no rule for T-bills, STRIPS or equities. Without one, valuation-service (VS-186, VS-187, VS-188) and ledger-service (LS-245, LS-246) would each have to invent a tax treatment.

## Decision

The rules below are in the `ADJUSTED_COST_BASIS` comment, the spec, and mirrored in its catalog entry.

### TBILL (IRC §§1281–1283)

- **Input:** `BondInput.cost_basis`, the same as the fixed-rate bonds.
- **Acquisition discount** per lot: `100 - price_i` (§1283(a)).
- **Ratable by default** (§1283(b)(1)): `acb_i = price_i + (100 - price_i) * d_held_i / d_total_i`. `d_held_i` is the days from the lot's acquisition to the valuation date, and `d_total_i` is the days from acquisition to maturity. Acquisition is the lot's `open_date` plus the settlement lag.
- **Constant yield on election** (§1283(b)(2)), with `short_term_discount_accrual = CONSTANT_YIELD` and daily compounding: `acb_i = price_i * (100 / price_i) ^ (d_held_i / d_total_i)`.
- **Not applied:** the OID, premium, market-discount and de minimis rules. `bond_premium`, `market_discount_inclusion` and `market_discount_accrual` are not read.
- **§1281 scope.** Only some holders, such as accrual-method taxpayers and dealers, must include the discount currently. Others may defer it to disposition. The measure always reports the accrued basis, as the outcome asks. Whether a holder must include it is not a valuation question.

### Why a separate T-bill election

`market_discount_accrual` (12) is the §1276(b)(2) election for market discount on bonds, and it only takes effect with `market_discount_inclusion = INCLUDE_CURRENTLY`. §1283(b)(2) is a different statute for short-term obligations, and it applies without any inclusion election. If both shared one field, a bond election would silently change T-bill basis. So field 13 is separate.

**Field 13 reuses `MarketDiscountAccrualMethodProto`.** Proto enum values share their package's scope, and `RATABLE` and `CONSTANT_YIELD` already exist in `fintekkers.models.portfolio`. A new enum with those names fails `protoc`, and prefixed names (`SHORT_TERM_RATABLE`) would break the success metric's wording. The enum's name is historical. It is never renamed: that would break wire and source compatibility. Unset (`UNSPECIFIED_ACCRUAL_METHOD`) means `RATABLE`.

### STRIPS (IRC §1286)

- **Input:** `BondInput.cost_basis`.
- Under §1286 each lot is an OID bond issued on its purchase date at its purchase price. OID is `100 - price_i`, accreted at constant yield from `price_i` to 100 at maturity. The issue-price OID rule (`IssuanceProto`) is not used.
- The existing de minimis rule applies (Treas. Reg. §1.1286-1(a)). The premium and market-discount elections do not.

### SOFR and FED_FUNDS FRNs

- A SOFR or Fed Funds FRN is a `CORP_BOND` or `AGENCY` with `frn_extension.reference_rate_index` `SOFR` or `FED_FUNDS`. No product type exists per index.
- Inputs, per-lot amortisation, OID, resets and missing data are as for the Treasury FRN (LM-383).
- **Coupon:** `coupon_i = rate(fixing_i) / 100 + spread / 10000`, on an actual/360 basis. There is no MMY conversion, because `rate` is already the published percent per annum. `fixing_i` is the daily fixing with the latest `fixing_date` on or before the lot's accrual start.
- **Model simplification.** A real SOFR or Fed Funds note accrues on daily rates compounded or averaged in arrears. The measure uses the single fixing at the lot's accrual start instead, the same as the Treasury FRN. This is stated in the proto comment, which is the spec.

### Equities (COMMON_STOCK, PREFERRED_STOCK, ADR, ETF)

- **Equal to `UNADJUSTED_COST_BASIS`**, read from `ValuationRequestProto.position_input`. `EquityInput` gains no field.
- `CostBasisInput` and the elections are not read for equities. There are no lots to amortise and no premium or discount.
- If `UNADJUSTED_COST_BASIS` is absent, the measure is absent with a warning, never 0.
- **Owner ruling, 29 Oct 2026.** It is reviewed when corporate actions land (splits, return of capital, spin-offs), because those adjust equity basis.

### Catalog

`applies_to` gains `TBILL`, `STRIPS`, `COMMON_STOCK`, `PREFERRED_STOCK`, `ADR` and `ETF`. The old `Treasury FRN other indices (e.g. SOFR): not defined yet` assumption is replaced by named `SOFR FRN`, `FED_FUNDS FRN`, `TBILL`, `STRIPS` and `Equities` assumptions. The elections default line names `short_term_discount_accrual (RATABLE)`.

**How success metric 2 is read.** "The SOFR and FED_FUNDS FRNs" are covered by `CORP_BOND` and `AGENCY`, which were already listed, plus the named assumptions. A structured index key in the catalog was rejected: it would change four loaders, and nothing reads it yet.

### FED_FUNDS_SERIES and fixing units

- `ProductTypeProto.FED_FUNDS_SERIES = 37` is the Fed Funds effective rate series, the counterpart of `SOFR_SERIES`. In `hierarchy.json` its parent is `INDEX`, with asset class `RATES`, instrument type `REFERENCE_INDEX` and default price type `RATE`.
- `ReferenceRateFixingProto.rate` for `FED_FUNDS` is the effective rate in percent, as the New York Fed publishes it (`4.33` = 4.33%). `bill_maturity_date` and `bill_issue_date` are unset for `SOFR` and `FED_FUNDS`. See `frn_reference_rate_fixings.md`.

## Consequences

- `measure_support(ADJUSTED_COST_BASIS, …)` answers `SUPPORTED` for the six new leaves, and `measures_for_input_type("equity")` gains `ADJUSTED_COST_BASIS`. valuation-service does not compute these yet. Until VS-186, VS-187 and VS-188 ship, and ledger-service sends the inputs (LS-245, LS-246), a caller may get `UNIMPLEMENTED`. The note in `test-fixtures/catalog/measures-for-input-type.json` says so.
- Old messages without field 13 decode it as `UNSPECIFIED_ACCRUAL_METHOD`, which means `RATABLE`. No migration is needed.
- Value 37 and field 13 are never removed or reused. If either is retired, it is marked deprecated.

## Checks

- `scripts/checks/lm536-proto-comments.sh` runs on only the `ADJUSTED_COST_BASIS` block. It checks the §1283(b)(2) and §1286 citations and the equity `position_input` rule. It also checks:
  - the old phrase is absent from `measure.proto` and all five catalogs;
  - the field 13 line says unset means `RATABLE`;
  - the `FED_FUNDS` units and the `bill_*` sentences are present;
  - every `T_BILL_13_WEEK` sentence is unchanged.

  `lm536-proto-comments.test.sh` breaks each of these in turn and expects the check to fail.
- `scripts/checks/wire-diff.py` rule `lm536` allows exactly value 37 and field 13 (`test-fixtures/field-changes/lm-536.json`).
- `test_lm536_acb_coverage.py` checks:
  - `applies_to` and the named FRN assumptions in all five catalogs;
  - where the `FED_FUNDS_SERIES` leaf sits;
  - that `lm536_undo` gives back main's `measure.proto` and catalogs byte for byte (`test-fixtures/catalog/lm-536-before.json`);
  - that the lines for election fields 10–12 are unchanged.
- The enum tests in Java, Python, Rust and JS map `FED_FUNDS_SERIES` to 37 and back, and allow only `AGENCY` and `FED_FUNDS_SERIES` beyond the frozen fixture. The round-trip tests in each language set field 13 and also leave it unset.
