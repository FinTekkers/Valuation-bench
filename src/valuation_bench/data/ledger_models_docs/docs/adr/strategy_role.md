# ADR: Strategy role

## Status

Accepted (LM-652; Plan LS-289, Gift Grove campaign accounting).

Additive only: one enum and one field. No existing `StrategyProto` field changes number, name or meaning, and no number is reused.

## Context

Gift Grove campaign accounting (LS-289) has to keep customer money apart from the business's own income. A strategy had no way to say which kind of money it holds, so every service would have to guess from the strategy name or invent its own label, and the labels would drift.

## Decision

| Addition | Why |
| --- | --- |
| `StrategyRoleProto` (`UNKNOWN_STRATEGY_ROLE = 0`, `CUSTOMER_PRINCIPAL = 1`, `BUSINESS_INCOME = 2`) | A closed, typed set that every wrapper can check. A free-form tag would let a typo pass the wire. |
| `StrategyProto.role = 12` | Carries the role on the strategy it describes. 12 was the next unused number (fields 1, 2 and 5-11 are taken). |

The comment on `StrategyRoleProto` in `ledger-models-protos/fintekkers/models/strategy/strategy.proto` is the only definition of each role. This ADR, the wrappers and the validators refer to it and do not restate it.

### Unset is not a role

- `role` is a plain proto3 enum with no `optional` keyword. Value `0`, `UNKNOWN_STRATEGY_ROLE`, means no role was declared, so no presence bit is needed.
- Every strategy saved before LM-652 has no field 12 on the wire and decodes as `UNKNOWN_STRATEGY_ROLE`. No backfill is needed.
- No wrapper defaults a role. Creating a strategy without one leaves `role` unset in Java (`new Strategy(id, name, parent, asOf)` or a `null` role), Python (`Strategy.create(..., role=None)`), Rust (`StrategyWrapper::create(..., None)`) and JS (`Strategy.create({...})` with no `role`).
- The role is not inherited: a child strategy with no role reads `UNKNOWN_STRATEGY_ROLE` whatever its parent's role is.
- The zero value is named `UNKNOWN_STRATEGY_ROLE`, not `UNKNOWN`, because proto3 enum values share their package's scope. It is this enum's `UNKNOWN`.

### The validator never requires a role

`StrategyRules.validate` (Java), `strategy_rules.validate` (Python), `validate_strategy` (Rust) and `strategy_rules.validate` (JS) return field-level violations for `uuid`, `as_of` and `strategy_name` only: the fields Java's `Strategy` constructor already required. No rule reads `role`, so an unset role and every role value pass. Services call these rules on strategy input instead of copying them; nothing in this repo calls them.

Java's `Strategy(StrategyProto)` constructor keeps its own `IllegalArgumentException` checks for the same three fields, because callers rely on their messages. The two are kept in step.

## Campaign strategies

A campaign such as Gift Grove books its money into at least two strategies, usually children of one campaign strategy:

- A `CUSTOMER_PRINCIPAL` strategy for the customers' funds the campaign holds.
- A `BUSINESS_INCOME` strategy for the fees and margin the business earns from the campaign.

Each role means what the `StrategyRoleProto` comment says. Reports that split customer money from business income group by `role`. They never infer it from the strategy name or from the parent.

The campaign's parent strategy may stay unset: it groups the two, and its own `role` says nothing about its children. A strategy still at `UNKNOWN_STRATEGY_ROLE` has not been classified. A report shows it as unclassified and never counts it in either total.

## Unrecognized values

A reader on an older release can receive a role number it does not know (only if a role is added later). Each language reads it differently:

| Language | Wrapper accessor | Raw number |
| --- | --- | --- |
| Java | `getRole()` returns `StrategyRoleProto.UNRECOGNIZED` | `getProto().getRoleValue()` |
| Python | `get_role()` returns the int as is | `proto.role` |
| Rust | `role()` returns `UnknownStrategyRole` (prost's getter) | `proto.role` |
| JS | `getRole()` returns the number as is | `proto.getRole()` |

None of them throws, and each re-serializes the number unchanged. The validators accept it.

## Rollback

Before release, revert the change. After release, never delete and reuse field 12: remove `role` and add `reserved 12; reserved "role";` to `StrategyProto`. Old bytes still decode, because unknown fields are skipped.
