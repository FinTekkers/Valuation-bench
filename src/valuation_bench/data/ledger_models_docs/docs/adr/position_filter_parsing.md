# ADR: Typed parsing of PositionFilterProto (Rust)

Status: accepted (LM-299). Rust-only; Java, Python and JS are a separate item.

## Context

Rust services read `PositionFilterProto` entries with getters such as
`PositionFilter::get_uuid`. They accept one encoding per field, and
`PositionFilter::matches` returns `false` for anything it does not understand.
Bad or unexpected filters were silently skipped (price-service PSR-2, PSR-3,
PSR-7).

## Decision

`PositionFilter::parse()` (in
`ledger-models-rust/fintekkers/wrappers/models/position_filter_parser.rs`)
returns every entry as a typed `ParsedFilter { field, operator, value }`, or
one `FilterParseError` for the first bad entry. It is all-or-nothing: a filter
never comes back with an entry skipped. `parse_entry` checks a single entry.
The existing getters and `matches` are unchanged. No proto changes; the proto
comments stay as they are.

### Field → kind table

| Kind | Fields | Accepted encodings |
| --- | --- | --- |
| UUID | `ID`, `SECURITY_ID`, `PORTFOLIO_ID`, `PRICE_ID` | packed `fintekkers.models.util.UUIDProto`, or `string_value` accepted by `Uuid::parse_str` (e.g. hyphenated) |
| Timestamp | `AS_OF` | packed `fintekkers.models.util.LocalTimestampProto`, or `string_value` in RFC 3339 **with an offset** (`2026-10-12T00:00:00Z`); strings are returned in UTC |
| Date | `EFFECTIVE_DATE`, `ISSUE_DATE`, `MATURITY_DATE`, `TRADE_DATE`, `SETTLEMENT_DATE`, `TAX_LOT_OPEN_DATE`, `TAX_LOT_CLOSE_DATE` | packed `fintekkers.models.util.LocalDateProto`, or `string_value` as `YYYY-MM-DD` |
| Enum | `TRANSACTION_TYPE`, `POSITION_STATUS` | `enum_value` within `TransactionTypeProto` / `PositionStatusProto` |
| Bool | `IS_CANCELLED` | packed `google.protobuf.BoolValue`, or `string_value` `true` / `false` |
| String | `ASSET_CLASS`, `PRODUCT_CLASS`, `PRODUCT_TYPE`, `SECURITY_DESCRIPTION`, `SECURITY_ISSUER_NAME`, `PORTFOLIO_NAME`, `TRADE_NAME` (LM-654) | `string_value`, or packed `google.protobuf.StringValue` (how Java and Python clients send it) |
| Unsupported | `SECURITY`, `CASH_IMPACT_SECURITY`, `PORTFOLIO`, `PRICE`, `STRATEGY`, `IDENTIFIER`, `TENOR`, `ADJUSTED_TENOR` | none: `UnsupportedField`. Filter on the object's id or attributes instead |

The table is an exhaustive `match` on `FieldProto` with no catch-all, so adding
a `FieldProto` value fails to compile until it is given a kind here. Update
this ADR in the same change.

### Other rules

- A packed value's `type_url`, when non-empty, must end in `/<full proto
  name>` (e.g. `/fintekkers.models.util.UUIDProto`, the wire name, not the
  Rust type name `UuidProto`). Otherwise `WrongValueKind`.
- `UNKNOWN_FIELD` (0) and numbers outside `FieldProto` give `UnknownField`.
- `UNKNOWN_OPERATOR` (0) and numbers outside `PositionFilterOperator` give
  `UnknownOperator`. Proto3 sends 0 when a client forgot the operator, so
  passing it through would recreate the silent-skip bug.
- An empty oneof gives `MissingValue`.
- Every `FilterParseError` carries the raw field and operator numbers, and its
  `Display` names them (`filter SECURITY_ID EQUALS: malformed UUID string ...`).
- The parser never panics on input: the module denies clippy's `unwrap_used`,
  `expect_used`, `indexing_slicing` and `panic`, and `cargo clippy --lib` runs
  in `scripts/checks/test.sh` and CI.

## Consequences

- Services get one call that either fully understands a filter or says
  exactly which entry is wrong, ready to map to `INVALID_ARGUMENT`.
- Errors stop at the first bad entry. A `to_violation()` returning
  `FieldViolationProto` is a possible follow-up.
- The same parser in Java, Python and JS is a separate item.

## TRADE_NAME and STRATEGY filter (LM-654)

Status: accepted (LM-654). Java, Python, JS and Rust.

### Context

Services could not filter transactions or positions by trade name, and a
`STRATEGY` filter only took a whole `StrategyAllocation`. JS clients send
strings, so they could not filter by strategy at all.

### Decision

- `FieldProto.TRADE_NAME = 34` is new; 34 was unused. No other value is
  renumbered or renamed, and `STRATEGY` keeps 11 and its role in grouping and
  `STRATEGY_VIEW`. Java adds `Field.TRADE_NAME` (a `String`) and
  `Transaction.getField(TRADE_NAME)` returns the trade name (`""` when
  unnamed). `Transaction.getFields()` is unchanged.
- Java also adds `Field.SETTLEMENT_STATUS` (a `SettlementStatusProto`), which
  mirrors the existing `FieldProto.SETTLEMENT_STATUS = 33` (LM-644).
  `Transaction.getField(SETTLEMENT_STATUS)` returns `getSettlementStatus()`
  (LM-645), so `UNSPECIFIED` when unset. No proto change.
- A `STRATEGY` filter value may be a strategy UUID or a strategy name. A row
  matches `EQUALS` when **any** strategy in its `StrategyAllocation` has that
  id, or exactly (case-sensitive) that `strategy_name`; not the parent path. A
  string that parses as a UUID matches by id **or** name, so the filter never
  has to guess which one the client meant.
- Strategy names are not unique. A name filter matches **every** strategy with
  that name; it never picks one.
- `NOT_EQUALS` keeps a row only when **no** strategy in its allocation
  matches. A row with no allocation is dropped for both operators (the
  existing null rule in `matches`).
- `STRATEGY` and `TRADE_NAME` accept only `EQUALS` and `NOT_EQUALS`.
- The proto comments on `FieldProto.STRATEGY` and `TRADE_NAME` are the spec.

Where the rule lives (option A: next to the `ASSET_CLASS` branch, no rule
table and no new value type):

| Language | Operator check | Row matching |
| --- | --- | --- |
| Java | `PositionFilter.addFilter` throws `IllegalArgumentException`, before type validation; the deserializer calls `addFilter`, so wire input is covered | `PositionFilter.matches` → public `strategyMatches` for `String` / `UUID` values. A `StrategyAllocation` value is accepted and stored as before |
| Python | `position_filter.matches` raises `ValueError`, before the `None` check | `matches` → public `strategy_matches` on the `StrategyAllocationProto`. `Position.get_field` now unpacks `STRATEGY` and `TRADE_NAME` and accepts a `FieldProto` value, so `filter_rows` works on `Position` rows |
| JS | `PositionFilter.addFilter` throws `Error` | none: `position_matcher.ts` has no `STRATEGY` rule |
| Rust | none: the parser decodes `TRADE_NAME` as a String; `STRATEGY` stays `UnsupportedField` | none |

Java's `Field.validateFieldValue` is unchanged: `Position` also uses it to
set field values, and a position's `STRATEGY` stays a `StrategyAllocation`.
`addFilter` alone accepts a `String` or `UUID` for `STRATEGY`.

### Consequences

- Services get INVALID_ARGUMENT-ready errors for a bad operator from Java's
  `addFilter` and the wire path.
- **Behaviour change:** Python `matches` now raises `ValueError`, and JS
  `addFilter` now throws, for a range operator on `STRATEGY` or `TRADE_NAME`.
  Range operators on an allocation were never meaningful.
- A strategy whose name is another strategy's UUID string matches both rows
  for that string. This is accepted: nothing is picked arbitrarily.
- Rust and the JS row matcher do not apply the `STRATEGY` rule; the proto
  comment is their spec until a follow-up adds it.
- Rollback: never reuse 34. Mark it `reserved 34;` if `TRADE_NAME` is ever
  removed.

## Several conditions per field (LM-659)

Status: accepted (LM-659). Java, Python, JS and Rust.

### Context

`PositionFilterProto.filters` is a repeated `FieldMapEntry`, so the wire can
carry two bounds on one field (`TRADE_DATE >= 2026-12-01` and
`TRADE_DATE <= 2026-12-31`). Java's `PositionFilter` stored conditions in a
`HashMap<Field, PositionComparator>`, so a second condition on a field
overwrote the first and a range became one-sided.

### Decision

- Every language keeps a filter as an **ordered list** of conditions, in
  insertion order. A field may appear more than once. Nothing is merged,
  deduped or reordered, and the serializers write one entry per condition.
- Matching **ANDs** every condition, including several on one field.
- No proto change.

| Language | Model | Evaluates |
| --- | --- | --- |
| Java | `PositionFilter` holds `List<Condition>`. `addFilter` appends (it used to replace); a `null` value removes every condition on the field. `getConditions()` and `getComparators(Field)` are new; `getFilters()` is deprecated and returns the first condition per field as a copy | `PositionFilter.filter`, `Transaction.isMatch` and `TaxLotDelta.isMatch` through `matchesAll`, which stops at the first failed condition |
| Python | new `PositionFilter` over `List[FilterSpec]`, with `to_proto` / `from_proto`. Strings are written as packed `StringValue` (Java's deserializer reads only packed values); `string_value` entries are read. **Enum fields are out of scope**: `TRANSACTION_TYPE` and `POSITION_STATUS` raise `ValueError` | `PositionFilter.filter`. A row that lacks the field (`Position.get_field` raises `ValueError`) counts as `None` and is dropped, as in Java and Rust. `filter_rows` is unchanged |
| JS | `FieldMapEntry[]`, as before. `getFilters(field?)` and `fromProto` are new | none |
| Rust | the proto, as before. `find_filters(field)` is new | `filter_positions`: string entries, and packed `LocalDateProto` entries compared as dates. A missing or non-date stored value drops the row |

### Consequences

- **Behaviour change (Java):** calling `addFilter` twice on one field now
  ANDs both conditions instead of keeping the second. `getFilters()` returns
  a copy, so mutating it no longer changes the filter. Both are in
  `docs/release-notes/lm-659.md`.
- Java now serializes in insertion order, not `HashMap` order. This is
  wire-compatible because receivers AND every entry.
- `test-fixtures/wire/lm-659-position-filter-range.hex` holds the Java bytes
  for the two-bound range; Python and Rust decode and evaluate them.
