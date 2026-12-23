# ADR: `AGENCY` product type for fixed-coupon agency bonds (LM-529)

## Status

Accepted

## Context

Agency debentures are fixed-coupon bonds issued by FHLB, FNMA, FHLMC and FFCB. `ProductTypeProto` had no value for them, so clients booked them as `CORP_BOND` and valuation could not tell them apart. `BondInput.yield_convention` already names `AGENCY` under STREET (LM-522, LM-527), and VS-184 needs a product type to key that rule on.

## Decision

### `AGENCY = 11` in `ProductTypeProto`

```proto
MORTGAGE_BACKED = 10;
// Fixed-coupon agency debenture (FHLB, FNMA, FHLMC, FFCB notes), LM-529.
// Not agency MBS: see MORTGAGE_BACKED.
AGENCY          = 11;
```

- 11 is the next free number in the Bonds (1-19) block. It was never assigned before and the enum has no `reserved` line.
- Additive only: no existing value is renumbered, renamed or removed. `scripts/checks/wire-diff.py` rule `lm529` allows this one value and nothing else.
- `AgencyProto` (package `fintekkers.models.security.bond`) is a different package, so the names do not clash in any binding.

### A leaf under `CREDIT_BOND`, next to `CORP_BOND`

```json
"AGENCY": { "parent": "CREDIT_BOND", "asset_class": "CREDIT", "instrument_type": "CASH", "label": "Agency Debenture", "status": "active" }
```

The helpers driven by `hierarchy.json` then treat it like a corporate bond with no code changes:

- **Input type:** `input_type_for` gives `bond` (from the `BOND` entry; a `FLOAT` coupon gives `frn`).
- **Default day count:** `default_day_count` gains `"AGENCY": "THIRTY_360_US"`, the same as `CORP_BOND`. Entries stay on leaves only.
- **Default price type:** `PERCENTAGE`, inherited from `BOND`.
- **Measure support:** every catalog row that covers `CORP_BOND` through `BOND` or `CREDIT_BOND` covers `AGENCY` too. `ADJUSTED_COST_BASIS` is the only row that lists leaves; `AGENCY` is added there next to `CORP_BOND`, and to the matching `measure.proto` applicability comment. So `measure_support(m, AGENCY)` equals `measure_support(m, CORP_BOND)` for every measure.
- **Wrappers:** Java `Security` and Rust `BondSecurity::from_proto` dispatch on `isDescendantOf(..., "BOND")`, so `AGENCY` gets the bond wrapper.

The label `Agency Debenture` keeps it apart from `MORTGAGE_BACKED` (`Agency MBS Pass-Through`).

## Consequences

- **Asset class is a known gap.** `AGENCY` gets `CREDIT`, as `CORP_BOND` does. Index providers (e.g. the Bloomberg US Aggregate) file agencies under "Government-Related". Moving it is a separate item; it does not change the input type, day count or measure answers.
- **Rows that name `CREDIT_BOND` cover `AGENCY` and `MUNI_BOND`.** A later rule meant for corporates or munis only must name leaves.
- **Rust consumers** with an exhaustive `match` on `ProductTypeProto` must add an `Agency` (or `_`) branch when they raise their ledger-models minimum.
- **Registry versioning:** a new `status: active` leaf is the easy path in `registry-versioning.md`. Releases follow the Deploy step's tag.

## Alternatives considered

- **Leaf under `GOV_BOND`** (`RATES` asset class). Rejected: about nine catalog rows name `CREDIT_BOND` and would each need `AGENCY` added by hand, and `descendantsOf("GOV_BOND")` would gain a non-Treasury leaf.
- **New abstract `GOV_RELATED_BOND` node.** Rejected: the largest change, a hierarchy schema bump and new public taxonomy nobody asked for yet.
