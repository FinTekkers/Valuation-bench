# ADR: MBS prepayment speed override, model yield and the speed used

## Status

Accepted (LM-597; plan option A, approved on the owner's delegation, 20 Dec). Additive only:

- `ValuationResponseProto` gains `DecimalValueProto psa_speed_used = 90`.
- **No new `MbsInput` field.** The PSA speed override and the model yield are LM-590's `MbsInput.prepayment` (11) and `MbsInput.model_yield` (15). See `docs/adr/mbs_pool_history_and_prepayment.md`.
- No new measure: WAL is LM-595's `WEIGHTED_AVERAGE_LIFE`, in years, with its formula unchanged.
- No wrapper logic. No builder sets a speed, a yield or `psa_speed_used`, and nothing defaults one.

The `lm597` rule in `scripts/checks/wire-diff.py` allows exactly this wire addition (`test-fixtures/field-changes/lm-597.json`). `scripts/checks/lm597-proto-comments.sh` checks the comments below and this ADR.

## Context

To value an agency MBS with a prepayment model, a client chooses the prepayment speed and may price at a yield instead of a price. The response never said which speed produced a model price, so model prices arrived unlabelled.

The plan took `MbsInput` fields `10` (`psa_speed_override`) and `11` (`model_yield`), leaving `12` upward for LM-596. Before this item merged, LM-590 shipped fields 10-15 on `MbsInput`, including both inputs this item planned:

| Number | Field (LM-590) | Role for LM-597 |
| --- | --- | --- |
| `11` | `prepayment` (`PrepaymentAssumptionProto`) | The PSA speed override: convention `PSA`, source `USER`, `speed` in percent. |
| `15` | `model_yield` | The model yield: a percentage like `coupon_rate` (5.1 = 5.1%), monthly compounded, used only when `clean_price` is unset. |

Fields `16`-`19` stay free. Adding a second speed field or a second `model_yield` would give one input two fields with two specs. So LM-597 reuses LM-590's fields, keeps their numbers, names, types and units, and adds only the output. The engine work (an MBS model in valuation-service) is VS-71; until it ships the bond engine ignores these inputs (G8).

## Decision

### psa_speed_used = 90

The PSA speed the MBS model ran at, so a client can label the model price with it. It sits on the shared `ValuationResponseProto` at `90`, the next free decade after `lot_cost_basis = 80`.

- **Unit: a percent** of the PSA benchmark: `150` = 150% PSA, `100` = 100% PSA. Not a decimal fraction and not a multiplier: `1.5` means 1.5% PSA.
- **Value:** `MbsInput.prepayment.speed` when the convention is `PSA`, whether the source is `USER` (an override) or `DERIVED` (`cprToPsa` over the history). Never read from `MbsExtensionProto.psa_speed`, whose comment says "PSA model multiplier", so its unit is not pinned. Never a default speed.
- **Set** whenever the MBS model runs, including when the price comes from `clean_price` rather than `model_yield`: the model price and every model measure in `measure_results` (for example `WEIGHTED_AVERAGE_LIFE`) are at this speed.
- **Unset** when the prepayment convention is `CPR`, since no PSA speed ran and the request's CPR labels the price. Also unset when no model price was produced, while MBS is still on the bond engine (G8, VS-71), and for every product other than MBS.

### Units: percent versus fraction

The PSA speed is a **percent** (`150`), not a fraction (`1.5`). `MbsExtensionProto.wac` is a **decimal fraction** (`0.045` = 4.5%), and so is `MbsExtensionProto.pass_through_rate`. LM-590's `MbsInput.model_yield` and `MbsInput.pass_through_rate` are percentages like `coupon_rate` (5.1 = 5.1%). A reader moving a value between a fraction field and a percent field multiplies or divides by 100. `wac` keeps its meaning and units: changing it would redefine an existing field.

### Precedence

`MbsInput.prepayment` overrides `MbsExtensionProto.psa_speed` for valuation, which is never a fallback (LM-590). `clean_price` drives the price measures; `model_yield` is used only when `clean_price` is unset (LM-590). This item changes neither rule.

### Errors: never a default, never bullet pricing

A model price needs a speed, a factor, a term and a price. A missing history, factor, speed, term or price is `INVALID_ARGUMENT`, naming the field (LM-590's `MbsInput` header). There is never a default speed and never a fallback to bullet pricing, and `psa_speed_used` is then unset. valuation-service enforces this under VS-71.

### WAL

WAL is reported with LM-595's `WEIGHTED_AVERAGE_LIFE` measure, in years, with its formula. This item adds no second WAL or average-life measure; the four language tests assert `MeasureProto` has exactly one value whose name contains `AVERAGE_LIFE` or `WAL`, and that it is `WEIGHTED_AVERAGE_LIFE`.

## Options considered

- **A (chosen): flat fields.** Planned as two flat `MbsInput` fields and one response field. LM-590 shipped the inputs first, so A now adds only the response field.
- **B: a nested prepayment message** on `MbsInput` and a result message on the response. Rejected: two new message types in every language. LM-590's `PrepaymentAssumptionProto` later took this shape for the input only.
- **C: the speed used as a new `PSA_SPEED_USED` measure.** Rejected: an assumption is not a measure, and it would add a catalog entry and measure-support row.

## Consequences

- Wire-compatible: an older reader sees field 90 as unknown.
- Rust callers that build `ValuationResponseProto` with a struct literal and no `..Default::default()` stop compiling when they upgrade (see `docs/release-notes/lm-597.md`).
- Rollback after release: never delete the field. Deprecate it, then reserve `90` with its name.
- VS-71 owns the runtime: one `INVALID_ARGUMENT` test per missing input, a happy path where `psa_speed_used` equals the PSA override, a CPR request with it unset, and the model itself.
- Follow-up (not here): pin the unit of `MbsExtensionProto.psa_speed`.
