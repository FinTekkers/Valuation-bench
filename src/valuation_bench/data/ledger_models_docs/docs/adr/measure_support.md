# Measure support by product type (LM-521)

## Context

Services such as valuation-service report, for each requested measure, whether
it can be valued for a security's product type, and why not when it cannot.
`catalog/measures.json` already holds the answer in each entry's `applies_to`
and `implemented` fields, but no binding exposed it, so each service would
parse the catalog itself and word the reason its own way.

## Decision

Every binding exposes one status enum, two reason constants and one accessor:

| | Rust | Python | Java | JS/TS |
| --- | --- | --- | --- | --- |
| Module | `wrappers::models::measure_support` | `fintekkers.wrappers.models.security.measure_support` | `common.models.security.MeasureSupport` | package index |
| Status | `MeasureSupport::{Supported, NotImplemented, NotApplicable}` | `MeasureSupport.SUPPORTED` / `NOT_IMPLEMENTED` / `NOT_APPLICABLE` | same names as Python | same names as Python |
| Accessor | `measure_support(measure, product_type)` | `measure_support(measure, product_type)` | `MeasureSupport.of(measure, productType)` | `measureSupport(measure, productType)` |
| Reason | `REASON_NOT_IMPLEMENTED`, `REASON_NOT_APPLICABLE`, `reason()`, `Display` | the constants, `.reason`, `str()` | the constants, `reason()`, `toString()` | the constants, `measureSupportReason()` |

The reason text is exactly `not implemented` and `not applicable`, one
constant per binding. `Display`, `str()` and `toString()` print the constant
for the two non-supported statuses and `supported` for `Supported`.
`reason()` is empty (`None` / `null`) for `Supported`.

### The rule

For a measure and a leaf product type, from the measure's catalog entry:

1. `applies_to` names neither the product type nor one of its ancestors in
   hierarchy.json: **not applicable**. This wins even when the entry is also
   `implemented: false` (the `UNKNOWN_MEASURE` sentinel, with an empty
   `applies_to`, is not applicable to every product type).
2. Otherwise `implemented: false`: **not implemented**.
3. Otherwise: **supported**.

"Covers" is the catalog `_doc` meaning, the one `measures_for_input_type`
already uses: a node such as `BOND` or `CREDIT_BOND` covers every product type
under it. So a measure whose `applies_to` lists `CREDIT_BOND` is applicable to
`CORP_BOND`. Read literally, "CORP_BOND in applies_to" would make almost every
bond measure not applicable, which contradicts the catalog's own definition.

`computed_by` and `depends_on` are ignored. **Supported does not mean
valuation-service computes it**: an input measure such as `DIRECTED_QUANTITY`
(computed by ledger-service) is supported for `CORP_BOND`. Callers that need
"valuation-service computes it" filter on `computed_by` themselves, or use
`measures_for_input_type`.

### Errors

| Case | Rust | Python | Java | JS/TS |
| --- | --- | --- | --- | --- |
| Product type not a leaf of hierarchy.json (e.g. `PRODUCT_TYPE_UNKNOWN`) | `ProductInputError::Validation`, one violation on `product_type` | `ModelValidationError`, same violation | `ModelValidationException`, same violation | `ModelValidationError`, same violation |
| Measure not a `MeasureProto` value (unknown int, `UNRECOGNIZED`, null) | cannot happen | `ModelValidationError` on `measure` | `ModelValidationException` on `measure` | `ModelValidationError` on `measure` |
| A `MeasureProto` value with no catalog entry, or a malformed entry | `ProductInputError::InvalidRegistry` | `InvalidRegistryError` | `IllegalStateException` | `Error` |

A measure missing from the catalog is a gap in the catalog, not bad caller
input, so it is the registry error each binding already uses for a broken
catalog (gRPC `INTERNAL`), never a guessed status. Bad caller input is
`INVALID_ARGUMENT`.

## Consequences

- Additive only: no proto change, no catalog change, and `measures_for_input_type`
  and its deprecated alias keep their signatures and results. The "does
  `applies_to` cover these nodes" check is one private helper per binding,
  shared by both accessors.
- Each binding's test derives the expected status for every catalog entry from
  `ledger-models-protos/catalog/measures.json` and `hierarchy.json`, while the
  binding reads its own bundled copy, so a stale copy fails CI.
- LM-604: `MORTGAGE_BACKED` answers `NOT_APPLICABLE` for `CURRENT_YIELD`,
  `MACAULAY_DURATION`, `PRESENT_VALUE`, `PRESENT_VALUE_CASHFLOWS`,
  `ACCRUED_INTEREST`, `CONVEXITY`, `DIRTY_PRICE`, `MODIFIED_DURATION` and
  `DV01` (was `SUPPORTED`), because their `applies_to` no longer reaches it;
  only `MARKET_VALUE` and `YIELD_TO_MATURITY` stay `SUPPORTED`, the measures
  the MBS cashflow engine computes. `implemented` is per measure, not per
  product, so narrowing `applies_to` is the only lever the catalog schema
  gives; it does not mean those measures are meaningless for an MBS.

## Amendment: per-product `not_implemented_for` (LM-595)

`implemented` is per measure, not per product: the gap LM-604 named. LM-595
specifies `MODIFIED_DURATION`, `CONVEXITY` and `DV01` for MBS (effective
measures, see their `measure.proto` comments) before the MBS engine computes
them. Listing `MORTGAGE_BACKED` in `applies_to` alone would answer `SUPPORTED`
and grow `measures_for_input_type("mbs")` to measures the engine does not
compute, undoing LM-604. Leaving MBS out of `applies_to` hides that the
measures apply.

So a catalog entry may carry an optional `not_implemented_for`: a list of
`ProductTypeProto` or `hierarchy.json` node names, each of which `applies_to`
must also cover (the name, or an ancestor of it). The rule gains one step:

1. `applies_to` covers neither the product type nor an ancestor: `NOT_APPLICABLE` (unchanged).
2. `implemented: false`: `NOT_IMPLEMENTED` (unchanged).
3. **New:** `not_implemented_for` names the product type or an ancestor: `NOT_IMPLEMENTED`.
4. Otherwise `SUPPORTED`.

`measures_for_input_type` skips an entry whose `not_implemented_for` names a
node of the input type's lineage, so `mbs` still returns `MARKET_VALUE` and
`YIELD_TO_MATURITY` only. Each binding checks the field with one helper next
to its `applies_to` helper (`_not_implemented_for_any`, `notImplementedForAny`,
`not_implemented_for_any`), on the same lineage walk. A field that is not a
list of names, or names a product `applies_to` does not cover, is the
registry error in the table above, never a silent status.

**`applies_to` alone no longer means supported.** Code that reads the raw
`measures.json` and ignores `not_implemented_for` will treat MBS duration,
convexity and DV01 as computed. Use `MeasureSupport` / `measure_support` or
`measures_for_input_type`, whose answers follow the full rule.

Status changes for callers: `MORTGAGE_BACKED` × `MODIFIED_DURATION`,
`CONVEXITY` and `DV01` go from `NOT_APPLICABLE` to `NOT_IMPLEMENTED`. Every
other answer is unchanged. When the MBS engine computes a measure, deleting
`MORTGAGE_BACKED` from its `not_implemented_for` (and the key, once empty)
turns it on: a catalog edit, no wrapper change.

LM-586 (owner ruling, 21 Dec) does that for all three: no catalog entry has
`not_implemented_for` now, and `MORTGAGE_BACKED` × `MODIFIED_DURATION`,
`CONVEXITY` and `DV01` answer `SUPPORTED`. The key and the rule stay for the
next measure that ships product by product.

