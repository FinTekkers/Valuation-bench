# ADR: Cash settlement lifecycle

## Status

Accepted (LM-644; Plan LM-631). This item adds the contract only: the protos, the catalog and this ADR, plus the `FEE` direction in each language. Lifecycle enforcement and settlement accessors come in LM-645 and LM-646.

Additive only: no existing field or enum value changes number, and no number is reused.

## Context

A transaction has a `settlement_date`, but nothing records whether its cash has actually moved. Anyone reconciling cash cannot tell an expected payout from a paid one. Fees have no transaction type, and the catalog listed `SETTLED` as a position status, which `PositionStatusProto` has never had.

## Additions

| Addition | Why |
| --- | --- |
| `SettlementStatusProto` (`UNSPECIFIED = 0`, `PENDING = 1`, `SETTLED = 2`) | Records whether the cash has moved. No existing enum says this (see "Not reused" below). `UNSPECIFIED` is the proto3 default, so every existing row decodes to it. |
| `TransactionProto.settlement_status = 17` | Carries the status on the transaction it describes. 17 is unused: the numbers jump from 16 (`settlement_date`) to 20. |
| `TransactionTypeProto.FEE = 9` | A fee is a cash payout that is neither a trade nor a client withdrawal. Booking it as `WITHDRAWAL` would hide what it is. Its direction is -1. |
| `FieldProto.SETTLEMENT_STATUS = 33` | Lets positions and transactions be queried and grouped by settlement status, next to `SETTLEMENT_DATE = 31` and `TRANSACTION_TYPE = 32`. The catalog entry is `SETTLEMENT_STATUS`. |

## Reuses

| Reused | Why |
| --- | --- |
| `settlement_date` (16) | Holds both dates: the estimated payout date while `PENDING`, and the actual payout date once `SETTLED`. A second date field would leave two dates to keep in step; the bitemporal store already keeps the old value. |
| `is_cancelled` (30) | Is the cancelled state. A `CANCELLED` status value would duplicate it and could disagree with it. |
| `DEPOSIT` (3) | Is a cash receipt: cash comes in, direction +1. |
| `WITHDRAWAL` (4) | Is a cash payout: cash goes out, direction -1. |

No other new transaction type is added: receipts and payouts other than fees use `DEPOSIT` and `WITHDRAWAL`.

## Not reused: `PositionStatusProto`

`PositionStatusProto` (`HYPOTHETICAL`, `INTENDED`, `EXECUTED`) says how certain a transaction is, not whether its cash has moved. An executed trade can still be waiting to settle. Its values and meaning do not change; its comment now points to `SettlementStatusProto`. The catalog's `POSITION_STATUS` description no longer lists `SETTLED`.

## Allowed moves

The allowed moves are pending → settled → cancelled:

- `PENDING` → `SETTLED` when the cash moves.
- `PENDING` → cancelled, or `SETTLED` → cancelled, by setting `is_cancelled = true`.

There is no move back to pending, and none out of cancelled. `UNSPECIFIED` reads and counts exactly as rows do today: nothing treats it as pending or as settled.

## History

Once a transaction is `SETTLED`, its `settlement_date` is the actual payout date. Reading the original estimate needs an `as_of` query: ask for the transaction as of a time before it settled.

## Fees and cash children

`FEE` is booked on the cash security, like `DEPOSIT` and `WITHDRAWAL`, so it has no cash child. Java `Transaction.createCashTransaction` and JS `Transaction.createCashTransaction` get no `FEE` case: a `FEE` on a non-cash security fails there, as `DEPOSIT` and `WITHDRAWAL` do today.

## Direction in each language

`FEE` has direction -1 in every language:

- Java `TransactionType.FEE.getDirectionMultiplier()`.
- JS `TransactionType.getDirectionMultiplier()`.
- Python `fintekkers.wrappers.models.transaction_type.transaction_direction` (new in LM-644).
- Rust `fintekkers::wrappers::models::transaction_type::transaction_direction` (new in LM-644).

The Python and Rust tables copy Java's values. `UNKNOWN` is handled differently on purpose, following each language's existing idiom: Java returns `null`, JS throws, Python raises `ValueError`, and Rust returns `None`. A later item that changes this changes all four.

## Java enforcement (LM-645)

`common.models.transaction.TransactionRules` enforces the lifecycle. Every result is a field-level `FieldViolationProto` on the typed input-error path (`ModelValidationException`); `object_id` is the transaction's UUID. The field names and messages are constants on `TransactionRules`, and the ports in LM-646 copy them exactly.

`validate(proto)` adds two checks:

| Check | Field | Message |
| --- | --- | --- |
| Top-level `settlement_status` is `PENDING` or `SETTLED` and `settlement_date` is unset | `settlement_date` | `settlement_date is required when settlement_status is PENDING or SETTLED` |
| `FEE` on an inline non-cash security (a link security is not checked) | `security` | `FEE is only allowed on a cash security` |

`UNSPECIFIED`, unset and unrecognised status numbers pass `validate` as before.

### Dividend credits (LM-676)

One exception to the `settlement_date` check, the same in Java, Python, Rust and JS: a top-level `PENDING` `DEPOSIT` with `dividend_id` set passes with `settlement_date` unset. It is a dividend's cash credit, owed from `ex_date` before the pay date may be known (`docs/adr/dividend.md`). The exception is narrow:

| Row | `settlement_date` unset |
| --- | --- |
| `PENDING` `DEPOSIT`, `dividend_id` set | passes |
| `SETTLED` `DEPOSIT`, `dividend_id` set | violation on `settlement_date`: the cash has moved, so its date is known |
| `PENDING` `DEPOSIT`, `dividend_id` unset | violation on `settlement_date`, as before |

Presence is the field's own presence (`hasDividendId`, `HasField("dividend_id")`, `dividend_id.is_some()`); its contents are not checked. `test-fixtures/transaction-settlement/cases.json` holds the three cases, and every language runs them.

`validateTransition(prior, next)` checks an update to a stored transaction. `requireValidTransition` throws `ModelValidationException` with the same violations. It does not run `validate`; callers run both. Rules, in order:

| prior | next | Result |
| --- | --- | --- |
| cancelled | not cancelled | violation on `is_cancelled`: `a cancelled transaction cannot change its settlement_status or is_cancelled` |
| cancelled | any status change | violation on `settlement_status`, same message |
| `SETTLED` | `PENDING` | violation on `settlement_status`: `a SETTLED transaction cannot move back to PENDING` |
| `PENDING` | `SETTLED` | allowed |
| `UNSPECIFIED` | `PENDING` or `SETTLED` | allowed, as rows move today |
| any | same status, `settlement_date` changed | allowed |
| not cancelled | cancelled | allowed |
| `PENDING` or `SETTLED` | `UNSPECIFIED` | violation on `settlement_status`: `settlement_status move not allowed: <from> -> <to>` |
| any | a different, unrecognised number | violation on `settlement_status`, same message |
| an unrecognised number | any other status | violation on `settlement_status`, same message |

The cancelled rows run first, so a cancelled `UNSPECIFIED` row cannot be un-cancelled. The comments above do not name moves back to `UNSPECIFIED` or to or from an unrecognised number, so they are refused (owner ruling, 22 Dec 2026).

`Transaction` carries the status: `getSettlementStatus()` returns `UNSPECIFIED` when it is unset, and `TransactionSerializer` reads and writes it. An unset status writes no bytes. The cash child copies the parent's status when it is built, and `setSettlementStatus` also updates an existing cash child. A bond's maturation leg, and its cash child, keep an unset status. `Transaction.createCashTransaction` refuses a `FEE` on a non-cash security, and any type with no cash child rule, with `ModelValidationException` on `security` or `transaction_type`. It no longer throws a bare `RuntimeException`.

## Python, JS and Rust ports (LM-646)

Each wrapper copies Java's `validate` settlement checks, `validateTransition` and `requireValidTransition`, with the same field names, messages and order:

| | Python `transaction_rules` | JS `transaction_rules` | Rust `transaction` |
| --- | --- | --- | --- |
| Transition | `validate_transition(prior, next)` | `validateTransition(prior, next)` | `validate_transition(&prior, &next)` |
| Throwing form | `require_valid_transition` raises `ModelValidationError` | `requireValidTransition` throws `ModelValidationError` | `require_valid_transition` returns `Err(Error::Validation(..))` |

`test-fixtures/transaction-settlement/cases.json` holds the cases. Java's `TransactionSettlementRulesTest` runs them against `TransactionRules` first, and the Python, JS and Rust tests run the same cases, so each port returns exactly what Java returns.

The `Transaction` wrappers gain a settlement status getter and setter (Python `get_settlement_status` / `set_settlement_status`, JS `getSettlementStatus` / `setSettlementStatus`, Rust `settlement_status` / `set_settlement_status`). An unset status reads `UNSPECIFIED`. Like Java, the setter also updates each cash child, and JS `createCashTransaction` copies the parent's status. Python gains `get_settlement_date() -> Optional[date]` and Rust `try_settlement_date() -> Result<Option<NaiveDate>, Error>`. JS already had `getSettlementDate`.

Wrapper differences from Java:

- **Setter on a link.** Python, JS and Rust refuse to set the status on a link transaction, hydrated or not, with a `settlement_status` violation: `settlement_status cannot be set on a link transaction`. A hydrated Python or JS link holds the `LinkCache`'s shared copy, so a write would change every other wrapper of that UUID. Java has no shared copy, so it sets the status.
- **Unrecognised number.** Rust's `settlement_status()` returns the typed `SettlementStatus` enum, and an unrecognised number reads as `Unspecified`. Python and JS return the raw number. Java reads `UNRECOGNIZED`. The rules compare raw numbers in every language, so `validate` and `validateTransition` agree.
- **Rust setter.** `set_settlement_status` takes `&mut self` and returns `Result<(), Error>`. It is the first mutating method on `TransactionWrapper`.
- **`UNKNOWN` direction.** This is unchanged from LM-644: Java returns `null`, JS throws, Python raises `ValueError` and Rust returns `None`.
