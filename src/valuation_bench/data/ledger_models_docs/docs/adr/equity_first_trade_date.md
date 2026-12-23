# ADR: Equity first trade date (IPO date)

## Status

Accepted (LM-633, from Plan US-414). Additive wire change: `EquityDetailsProto` gains `fintekkers.models.util.LocalDateProto first_trade_date = 1`. `BondDetailsProto.issue_date` changes its comment only. `scripts/checks/wire-diff.py` rule `lm633` allows exactly this addition (`test-fixtures/field-changes/lm-633.json`).

## Context

An equity had nowhere to record when it started trading. `EquityDetailsProto` was an empty type marker in the `non_bond_details` oneof, so equity issue-date readers fell back to `bond_details.issue_date`, which means a bond's auction date, not a stock's listing. MDI-223 is waiting to load Yahoo first-trade dates and needs a field to put them in.

## Decision

### A new equity field, not a reuse of `bond_details.issue_date`

`first_trade_date` is the IPO date. If the stock never had an IPO (direct listing, spin-off), it is the first date it traded on an exchange. Example: AAPL `1980-12-12`. It sits on `EquityDetailsProto` because that is where equity-only data belongs; putting a stock's listing date in `bond_details` would mean creating bond details on a stock and mixing two meanings in one field. Field 1 is the first number in a message that had no fields, so nothing is renumbered or reused.

### What counts as an equity

A security is an equity when `equity_details` is set (the `non_bond_details` oneof case is `equity_details`). The rule is the same in all four languages. `product_type == COMMON_STOCK` alone does not make an equity for this purpose: a `COMMON_STOCK` without `equity_details` keeps today's path and reads `bond_details.issue_date`, so existing data and tests do not change meaning.

### Issue-date readers

For an equity, every issue-date reader returns `equity_details.first_trade_date` and never reads `bond_details.issue_date`, even when the latter is set:

- Java: `Security.getField(ISSUE_DATE)` (through `optionalIssueDate()`) and the new `EquitySecurity.getIssueDate()`.
- JS: `Security.getIssueDate()` and `getField(ISSUE_DATE)`.
- Python: `Security.get_issue_date()` and `get_field(ISSUE_DATE)`.
- Rust: `Security::issue_date()`.

Every other security type (bond, TIPS, FRN, MBS, cash, ...) keeps its `bond_details.issue_date` path unchanged.

### Unset is absent, never a placeholder

The field is message-typed, so it has presence in every language. Unset means unknown: readers return `null` (Java, JS), `None` (Python, Rust), never a default such as `1970-01-01`. Payloads written before LM-633 carry no field 1 and read as unset.

### Python: equities return `None`, bonds raise

Python `get_issue_date()` raises `ValueError` when a non-equity has no `bond_details.issue_date`. For an equity it returns `None` when `first_trade_date` is unset, as the other three languages do. The three cases (equity, set bond date, neither) are in its docstring. `get_field(ISSUE_DATE)` returns `None` in every unset case, as before.

## Options rejected

- **Typed equity wrapper classes in JS, Python and Rust**, overriding the issue-date reader. About three new types plus factory changes, and code calling the base `Security` reader on an equity would miss the new date unless the factory was used.
- **One issue-date resolver per language for every type.** It moves bond, TIPS, FRN, MBS and cash onto new code for a change that only concerns equities.

## Tests

`ledger-models-protos/fixtures/equity_first_trade_date_golden_cases.json` holds three cases (AAPL `1980-12-12`, unset, and unset with a bond issue date that must be ignored). Java `EquityFirstTradeDateTest`, JS `equity-first-trade-date.test.ts`, Python `test_equity_first_trade_date.py` and Rust `equity_first_trade_date_test.rs` read it. The Python test also checks the descriptor: field 1, type `fintekkers.models.util.LocalDateProto`.
