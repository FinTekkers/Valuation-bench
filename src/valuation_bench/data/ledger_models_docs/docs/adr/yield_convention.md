# ADR: yield_convention — COMPOUNDED or STREET yield in a bond's final coupon period

## Status

Accepted (LM-522), moved by LM-527 (owner ruling, 28 Nov 2026). The field is `BondInput.yield_convention = 30` in `product_inputs.proto`, of type `YieldConventionProto` (`COMPOUNDED = 0`, `STREET = 1`). The enum moved into `product_inputs.proto` with it; its package, full name (`fintekkers.requests.valuation.YieldConventionProto`), values and semantics are unchanged. `ValuationRequestProto.yield_convention = 90`, where LM-522 first put the field (released in 1.1.71), is removed, and `ValuationRequestProto` reserves 90 and the name `yield_convention`. The `lm522` rule in `scripts/checks/wire-diff.py` allows exactly this move (from `test-fixtures/field-changes/lm-522.json`). valuation-service does the maths in VS-177; no ledger-models binding or wrapper computes a yield, duration or DV01.

Amended by LM-579 (owner ruling, 18 Dec 2026): `STREET` also selects the Treasury final-period rule for `TREASURY_NOTE` and `TREASURY_BOND`, on its own day basis. No field, tag or enum value changed.

## Context

Valuation always compounds a bond's yield at its coupon frequency (`MeasureProto` `YIELD_TO_MATURITY`), even in the final coupon period. The market quotes many corporate bonds in that period with a simple money-market yield, so for bonds close to maturity our yield, durations and DV01 differ from what traders see. A client could not ask for the street figure.

LM-522 added the option to `ValuationRequestProto`, as a request-wide setting. The owner ruled on 28 Nov 2026 that it belongs on `BondInput`: the yield convention is a per-product calculation choice, like `TipsInput.assumed_inflation_rate`, not a request-wide setting like `settlement_convention`. No consumer read the request field: valuation-service's only user, VS-177, had not started.

## Decision

### One enum field on BondInput, implicit presence

```proto
// product_inputs.proto
enum YieldConventionProto {
  COMPOUNDED = 0;
  STREET = 1;
}
// BondInput
YieldConventionProto yield_convention = 30;
```

- **On `BondInput` only.** `TipsInput`, `FrnInput` and `MbsInput` do not carry the field. `BondInput` uses tags 1, 2, 10 and 20; 30 was never used in `BondInput`.
- **The enum lives beside its only user.** `valuation_request.proto` imports `product_inputs.proto`, so the enum cannot stay in `valuation_request.proto` without an import cycle. It keeps package `fintekkers.requests.valuation`, so its full name is unchanged.
- **No name collision.** Proto3 enum values share the package scope. Nothing else in `fintekkers.requests.valuation` is named `COMPOUNDED` or `STREET`.
- **Default is today.** `COMPOUNDED` is value 0, so a `BondInput` without the field reads COMPOUNDED in every binding and is valued exactly as before. Request bytes written by v1.1.62 decode with `product_input.bond.yield_convention` COMPOUNDED (`test-fixtures/wire/lm-509-request-v1.1.62.hex`).
- **Implicit presence.** Unset and an explicit COMPOUNDED are the same on the wire. Nothing needs to tell them apart.
- **The comment is the spec.** The `BondInput.yield_convention` comment states the formula, when STREET applies and the day basis. The `STREET` enum value repeats the citation and says that the existing "Street/SIFMA stub convention" (`w = DSC/E`) in `measure.proto` is COMPOUNDED, not STREET.

### The STREET rule (owner ruling, 28 Nov 2026)

Under STREET, the G-33 basis applies only to CORP_BOND and AGENCY bonds with one cash flow left (a fixed coupon, with redemption plus the final coupon still to pay):

```
y = (redemption + final coupon) / dirty price − 1, annualised as 360 / days to maturity
```

- **Source.** MSRB Rule G-33(b)(ii)(B)(2), the public regulator formula for a security with one coupon period or less to redemption: `Y = [(RV + R/M) − (P + AI)] ÷ (P + AI) × (M × E ÷ DSR)`.
- **Day basis: actual days / 360.** Owner's stated convention, not inferred from vendor output: days to redemption (`DSR`) are actual days from the effective settlement date (`ValuationRequestProto.settlement_convention`, LM-509) to maturity, and the year (`M × E`) is 360. So `M × E ÷ DSR = 360 ÷ actual days`. This matches the street convention used by Bloomberg and iFAST.
- **Dirty price** is `BondInput.clean_price` plus accrued interest on the bond's day count (LM-516).
- **Check:** AAPL, redemption 100, final coupon 1.675, dirty price 100.75922, 70 days: `(101.675 ÷ 100.75922 − 1) × 360 ÷ 70 = 4.674%`.
- `AGENCY` is `ProductTypeProto` 11 (LM-529, see `docs/adr/agency_product_type.md`).

### The Treasury final-period rule (LM-579, owner ruling, 18 Dec 2026)

`STREET` on a `TREASURY_NOTE` or `TREASURY_BOND` with a fixed coupon and one cash flow left (one coupon period or less to maturity) selects the US Treasury convention: simple interest over the remaining fraction of the period.

```
dirty = (100 + C/f) / (1 + (y/f) × DSR/E)
y     = ((100 + C/f) / dirty − 1) × f × E / DSR
```

- **Day basis: E = actual days in the coupon period** (last coupon date to maturity), whatever the bond's `day_count`. `DSR` is the actual days from the effective settlement date (`settlement_convention`, LM-509) to maturity. `C` is the annual coupon per 100 face and `f` the coupons per year.
- **Source.** The knowledge library's bond-maths `#price`. LM-571's approved golden case `final-period-simple-interest-clean` expected it and was moved here by owner ruling (18 Dec 2026).
- **Accrued interest** stays on the bond's day count (`ACT_ACT_ICMA`: `C/f × days accrued / E`).
- **Check:** 9.25% semi-annual `TREASURY_NOTE`, maturity 2030-06-01, settlement 2030-03-01, `ACT_ACT_ICMA`, y = 5%: `dirty = 104.625 / (1 + 0.025 × 92/182) = 103.31932`, accrued `4.625 × 90/182 = 2.28709`, clean `101.03223`. `COMPOUNDED` gives `101.04010`. The 12 approved cases are in `test-fixtures/golden/lm-579.json`.
- **CORP_BOND and AGENCY are unchanged:** G-33 on actual days / 360.

### Applicability

Other bond types ignore it.

| `BondInput.security.product_type` | With `STREET` |
| --- | --- |
| `CORP_BOND` (and `AGENCY`), fixed coupon, one cash flow left | STREET |
| `CORP_BOND` / `AGENCY` with more than one cash flow left, or a coupon that is not fixed | COMPOUNDED |
| `TREASURY_NOTE` / `TREASURY_BOND`, fixed coupon, one cash flow left | STREET (Treasury rule, E basis) |
| `TREASURY_NOTE` / `TREASURY_BOND` with more than one cash flow left, or a coupon that is not fixed (e.g. FLOAT) | COMPOUNDED |
| Other Treasuries: `TBILL`, `TIPS`, `TREASURY_FRN`, `STRIPS` | COMPOUNDED |
| Every other bond (`SOVEREIGN_BOND`, `MUNI_BOND`, `MORTGAGE_BACKED`) | COMPOUNDED |

LM-522 left Treasuries COMPOUNDED: 31 CFR 356 Appendix B has no final-period rule for notes or bonds (its only simple yield, VI.D.1, is for bills). LM-579 (owner ruling, 18 Dec 2026) widens `STREET` to `TREASURY_NOTE` and `TREASURY_BOND` on the E basis, sourced from the knowledge library's bond-maths `#price`, rather than adding an enum value. `TIPS` is inflation-indexed with its own `TipsInput` and stays out; adding it needs its own source. Munis, sovereigns and others can be added later, each with its own sourced basis.

Durations and DV01 follow the yield actually used. Accrued interest and `clean_price` do not change. A fallback raises no error.

## Alternatives

- **Keep the field on `ValuationRequestProto` (LM-522).** Rejected by owner ruling (28 Nov 2026): the convention is a per-product choice, and one request-wide value cannot differ by bond.
- **Deprecate tag 90 first, remove it later.** Leaves two places for one setting, which would need a precedence rule, and protects no consumer: none read tag 90.
- **A separate `yield_convention.proto` for the enum.** Adds a file to every generator for an enum with one user.
- **Echo the applied convention in `ValuationResponseProto`.** Lets a client see that STREET fell back to COMPOUNDED, but widens the contract and makes VS-177 fill a second field. It can be added later without a break.
- **A new enum value for the Treasury rule (LM-579).** One formula and one basis per value, but it changes the input of an approved golden case (`street` on a `TREASURY_NOTE`), and a client with a mixed corporate and Treasury book would have to pick a value per product type.
- **A separate `final_period_form` field on `BondInput` (LM-579).** Keeps "which market convention" apart from "which final-period formula", but two fields can disagree (`STREET` plus a simple-interest form on a corporate bond) and need a precedence rule, the two-places problem rejected above.
- **An `optional` field with explicit presence.** Tells "unset" from "explicitly COMPOUNDED", but adds `has`/`clear` and `Option` handling in every binding for no current need.

## Consequences

- **One value, two bases.** `STREET` means the market's simple yield in the final period; the product type picks the basis (actual / 360 or E). Read the applicability table.
- **Behaviour change (LM-579).** A `TREASURY_NOTE` or `TREASURY_BOND` in its final period with `STREET` set used to fall back to COMPOUNDED; it now gets the Treasury rule. No consumer computed `STREET` yet (VS-177).
- **Silent fallback.** A STREET bond that falls back to COMPOUNDED (a TBILL, a bond with two cash flows left) gives a response that looks the same as a COMPOUNDED one; the client cannot tell which yield it got. VS-177 must not invent its own signal; a response echo is the follow-up if one is needed.

### Migration from 1.1.71 (LM-527)

- **Wire break on tag 90.** `ValuationRequestProto` reserves 90 and the name `yield_convention`. A sender still writing tag 90 has it dropped as an unknown field; it never reaches `BondInput`. Set `product_input.bond.yield_convention` instead. Approved as a breaking change by the owner ruling of 28 Nov 2026; no consumer read the field.
- **Python and JS import the enum from its new module.** `YieldConventionProto` is in `fintekkers.requests.valuation.product_inputs_pb2` (Python) and `fintekkers/requests/valuation/product_inputs_pb` (JS), no longer in `valuation_request_pb2` / `valuation_request_pb`.
- **Java and Rust type paths are unchanged.** Java `fintekkers.requests.valuation.YieldConventionProto` (`java_multiple_files`) and Rust `fintekkers::requests::valuation::YieldConventionProto` are where they were.
- **Rust struct literals.** Rust code that builds `BondInput` with a struct literal and no `..Default::default()` must add `yield_convention` when it raises its ledger-models minimum, as with `settlement_convention` (LM-509). Code that builds `ValuationRequestProto` that way must drop `yield_convention`.
- A service raises its ledger-models minimum only when its code reads `BondInput.yield_convention`.
- Never reuse `ValuationRequestProto` number 90 or the name `yield_convention`, `BondInput` number 30, or the enum numbers. If `BondInput.yield_convention` is removed, reserve 30 and the name as LM-514 did.
