# ADR: Field-level rules for a bond's call terms

## Status

Accepted (LM-552, Plan LM-520).

## Context

LM-550 put a call schedule on `BondDetailsProto` (`call_schedule`, entries of `CallScheduleEntryProto`) and deprecated `call_date`, which now means the first `PAR_CALL` date. The proto comments say writers list entries in ascending `start_date` order, but nothing checked it: a writer could store entries out of order or after maturity, or a `MAKE_WHOLE` entry with no spread, and valuation would price the bond on bad terms. Under "Models first" the rules belong in the shared security validator, so every service gets the same field-level errors.

## Decision

### The rules

The rules run in each language's existing security validator whenever `bond_details` is present and the security is not a link. They do not depend on product type.

| # | Rule | Violation path | Fires when |
|---|---|---|---|
| R1 | A schedule needs `callable` | `bond_details.callable` | `call_schedule` is non-empty and `callable` is false |
| R2 | Entries sorted | `bond_details.call_schedule[i].start_date` | entry `i` (i ≥ 1) has a `start_date` not strictly after entry `i-1`'s |
| R3 | Entries before maturity | `bond_details.call_schedule[i].start_date` | an entry's `start_date` is on or after `maturity_date` |
| R4 | `MAKE_WHOLE` has a spread | `bond_details.call_schedule[i].make_whole_spread_bps` | the entry's type is `MAKE_WHOLE` and `make_whole_spread_bps` is unset |
| R5 | `call_date` is the first `PAR_CALL` | `bond_details.call_date` | `call_date` is set, a `PAR_CALL` entry exists, and they differ |

- **Paths carry the `bond_details.` prefix**, like every other security violation (`bond_details.maturity_date`, `bond_details.coupon_rate`): the path is relative to the security, as `FieldViolationProto.field` requires. The spread path uses the proto field name, `make_whole_spread_bps`.
- **R2 is strict.** Two entries on the same date are unsorted: nothing says which applies on that date. R2 compares each entry with the one directly before it.
- **R3 is strict.** An entry on `maturity_date` fails: a call must fall before maturity.
- **R2 and R3 can both fire on one entry.** Each rule adds its own violation, so the same path appears twice. Tests compare sorted path lists with duplicates kept.
- **A zero spread counts as set** for R4. Unset means no `make_whole_spread_bps` message, or one whose `unscaled_value` is empty, the same as every other decimal.
- **R5 uses the earliest `PAR_CALL` by date**, not by list position, so it does not depend on R2.
- **Unset or invalid dates are skipped.** Invalid is a month or day that does not exist, or a year outside 1-9999 (Python's `date` range), so all four languages agree. An entry with no usable `start_date` takes no part in R2, R3 or R5.
- **Nothing else.** A callable bond with no schedule is valid, and so is a callable bond with only `call_date`: valuation only warns about it. A schedule with no `PAR_CALL` places no constraint on `call_date`. `price` is not checked.

### Where they live

| Binding | Validate (violations) | Require valid | Typed input error |
|---|---|---|---|
| Java | `SecurityRules.validate(SecurityProto)` | `SecurityRules.requireValid` | `ModelValidationException` |
| Python | `security_rules.validate(SecurityProto)` | `security_rules.require_valid` | `ModelValidationError` |
| JS/TS | `security_rules.validate(SecurityProto)` | `security_rules.requireValid` | `ModelValidationError` |
| Rust | `validate_security(&SecurityProto)` | `require_valid_security` | `Error::Validation(Vec<FieldViolationProto>)` |

- Each module exports the path constants (`CALLABLE`, `CALL_DATE`, `CALL_SCHEDULE`) and a path builder (`callScheduleField` / `call_schedule_field`). The rule function itself stays private.
- Java's `validate` used to return early for a security that is not a bond. Its bond-only rules (face_value, issue_date, the date order and the TBILL coupon) keep that gate; the call-term rules now run on any security with `bond_details`, like the other three languages.
- As with the other security rules, `Security.fromProto` and the wrapper constructors do not call these rules: stored rows that break them still load. Writers call the validator before saving.
- The proto comments are unchanged. They describe what a schedule means; these rules check that a written schedule says it consistently.

### One shared fixture

`ledger-models-protos/fixtures/call_schedule_rules_cases.json` holds every case and its exact expected paths. Java `CallScheduleRulesTest`, Python `test_call_schedule_rules.py`, JS `security.callSchedule.test.ts` and Rust `call_schedule_rules_test.rs` each build the `SecurityProto` from the case and compare paths. Each loader rejects unknown keys and enum names, and checks that every rule has a failing and a passing case, so a typo cannot turn a case into a no-op.

## Consequences

- A writer that sends an invalid call schedule now gets the typed input error (INVALID_ARGUMENT) after it upgrades. Java transaction validation reaches the same rules, so a transaction embedding such a security fails too. The release notes say so.
- In Java, a non-bond security that carries `bond_details` is now checked for call terms.
- Adding a rule means one fixture edit plus the same small change in four languages.
