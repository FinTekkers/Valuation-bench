# ADR: Yield to worst and yield to next call; call_yields on the valuation response

## Status

Accepted (LM-551; Plan LM-520). Additive only:

- `MeasureProto.YIELD_TO_WORST = 33` and `MeasureProto.YIELD_TO_NEXT_CALL = 34`.
- New message `CallYieldProto` in `valuation_response.proto`.
- `ValuationResponseProto.call_yields = 70` (repeated `CallYieldProto`) and `ValuationResponseProto.yield_to_worst_date = 71` (`LocalDateProto`).
- `ErrorCode.CALLABLE_WITHOUT_SCHEDULE = 2` and `ErrorCode.NO_CALL_AFTER_SETTLEMENT = 3`.

No value or field is renumbered, renamed or removed. 31 stays reserved (LM-514) and 32 stays `TAX_PROFIT_LOSS` (LM-540). `YIELD_TO_MATURITY`, `BondDetailsProto` and the call schedule messages (LM-550, LM-552) are unchanged. `scripts/checks/wire-diff.py` rule `lm551` allows exactly these additions (`test-fixtures/field-changes/lm-551.json`).

## Context

Callable credit bonds are quoted by yield to worst or yield to call. FinTekkers could only return yield to maturity, so its numbers did not match the quotes. LM-550 put the call schedule on `BondDetailsProto` and wrote the street convention for pricing a call into `call_schedule.proto`. This item adds the contract for the results. valuation-service (VS-199) selects the candidates and solves the yields; ledger-models only carries them, in every language.

## Decision

The `measure.proto`, `valuation_response.proto` and `error.proto` comments are the spec. In short:

- **`YIELD_TO_WORST`**: the lowest yield over each non-make-whole call candidate after settlement, plus maturity. Candidate dates follow `CallTypeProto`'s rules: a window open at settlement uses the notice date, settlement + 30 calendar days, and a `ONE_TIME` call on or before settlement is ignored (LM-556, [call_at_settlement.md](call_at_settlement.md)). MAKE_WHOLE is excluded from worst, as in `call_schedule.proto` and VS-199.
- **`YIELD_TO_NEXT_CALL`**: the yield to the first non-make-whole call after settlement.
- Both use `YIELD_TO_MATURITY`'s formula with N running to the redemption date and the redemption price as principal, in its units (decimal, 0-1 scale).
- Both apply to `CREDIT_BOND` and its children (`catalog/measures.json`).

### Fields 70 and 71 on ValuationResponseProto

```proto
repeated CallYieldProto call_yields = 70;
fintekkers.models.util.LocalDateProto yield_to_worst_date = 71;

message CallYieldProto {
  fintekkers.models.util.LocalDateProto redemption_date = 1;
  fintekkers.models.util.DecimalValueProto price = 2;
  fintekkers.models.security.bond.CallTypeProto call_type = 3;
  fintekkers.models.util.DecimalValueProto redemption_yield = 4;
}
```

- **Field 70, `call_yields`**: one entry per redemption candidate, in ascending `redemption_date` order. **Maturity is always the last entry**: `price` 100, `call_type` `UNKNOWN_CALL_TYPE`. Filled when `YIELD_TO_WORST` or `YIELD_TO_NEXT_CALL` is requested; empty otherwise.
- **Field 71, `yield_to_worst_date`**: the `redemption_date` of the entry with the lowest `redemption_yield`. Unset when `call_yields` is empty.
- `call_type` reuses LM-550's `CallTypeProto` (imported from `bond/call_schedule.proto`); no second call-type enum. It is never `MAKE_WHOLE`.
- 70 and 71 start a new block after `measure_asof_date = 61`, leaving 62-69 free for the settlement group.
- Old bytes parse with `call_yields` empty and `yield_to_worst_date` unset. No migration.

Example: a 7% semi-annual bond due 2030-06-15, settlement 2026-12-15, clean 104, ONE_TIME calls 2027-12-15 at 103.5, 2028-12-15 at 101.75 and 2029-12-15 at 100. `call_yields` has 4 entries with yields 6.257405%, 5.694154%, 5.53459% and 5.722651% (maturity, last). `YIELD_TO_WORST` = 0.0553459, `yield_to_worst_date` = 2029-12-15, `YIELD_TO_NEXT_CALL` = 0.06257405. These are the approved golden cases in `ledger-models-protos/fixtures/call_yields_golden_cases.json`; VS-199 tests its maths against the same case ids.

### Fallbacks: one named error, one named warning

| Case | Measures | `call_yields` | Summary |
|---|---|---|---|
| Callable, empty or MAKE_WHOLE-only schedule | absent | empty | error `CALLABLE_WITHOUT_SCHEDULE` |
| No non-make-whole call candidate left after settlement (LM-556) | equal `YIELD_TO_MATURITY` | maturity entry only | warning `NO_CALL_AFTER_SETTLEMENT` |
| Not callable | equal `YIELD_TO_MATURITY` | maturity entry only | none |

- `CALLABLE_WITHOUT_SCHEDULE` is used on `ErrorProto`. A bond marked callable with nothing to price is an input problem, never a silent yield to maturity.
- `NO_CALL_AFTER_SETTLEMENT` is used on `WarningProto`. The bond was callable, but no call candidate is left (every call is on or before settlement, or an open window ends within the notice period), so yield to maturity is the right answer; the warning says why.
- The ErrorProto/WarningProto scoping lives in the comments only: `ErrorCode` is already shared by both messages.

### Ties

When two entries share the lowest yield, `yield_to_worst_date` is the **earliest** date. This gives field 71 one meaning. VS-199 confirms it before release.

### Why 33 and 34

The item text first said 32 and 33. `TAX_PROFIT_LOSS` already owns 32 (LM-540) and 31 is reserved for good (LM-514). 33 and 34 are the next free values. VS-199 must code to 33 and 34.

### Why `redemption_yield`, not `yield`

`yield` is a keyword in Python and Rust (prost would emit `r#yield`). The field keeps the planned order and meaning: date, price, call type, yield.

### Why `implemented: true`

Metric 1 asks `measure_support` to report both measures as `SUPPORTED` for `CREDIT_BOND`. Horizon's Deploy step tags every merge, so this release reports them as supported before VS-199 computes them. The window is recorded in `docs/release-notes/lm-551.md`. If VS-199 slips, a patch flips both entries to `implemented: false`.

## Alternatives rejected

- **A nested `CallYieldAnalysisProto` at field 70**: the schedule and the worst date would travel together, but it changes the field layout VS-199 codes to.
- **Contract first, tests later**: ships new fields with no round-trip proof in any language.

## Consequences

- Wrappers add no yield solving and no call-date selection in any language: callers use the generated accessors (`getCallYieldsList()`, `call_yields`, `Vec<CallYieldProto>`). `scripts/checks/lm551-proto-comments.sh` fails if a wrapper mentions the new names.
- After release, 33, 34, fields 70 and 71, and error codes 2 and 3 are never renumbered or reused. A withdrawal marks the fields `[deprecated = true]` and sets the catalog entries to `implemented: false`.
