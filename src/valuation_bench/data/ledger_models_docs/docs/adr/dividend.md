# ADR: Cash dividends (`DividendProto`)

## Status

Accepted (LM-591, filed by Plan LM-558). Protos, comments, the `Dividend`
wrapper in Java, Python, Rust and JS, and round-trip tests only. Storage and
the two `Security` RPCs are the security service's; total-return series are
`Valuation.RunPriceSeries`, served by `Security.GetPriceSeries` (both
planned, not in this repo yet).

## Context

ledger-models could not describe a dividend. Total return on an equity needs
each cash distribution with its dates and amount, and the services had no
shared shape for one, so each would invent its own.

## Decision

A plain record in `fintekkers/models/security/corporate_action/dividend.proto`:

```
enum DividendTypeProto { UNKNOWN_DIVIDEND_TYPE = 0; REGULAR = 1; SPECIAL = 2; }
DividendProto { object_type = 1; version = 2;
                UUIDProto uuid = 5; LocalTimestampProto as_of = 6;
                UUIDProto security_id = 10;
                LocalDateProto ex_date = 11; record_date = 12; pay_date = 13;
                DecimalValueProto amount = 14;
                SecurityProto settlement_currency = 15;   // is_link = true
                DividendTypeProto dividend_type = 16; }
```

The proto comments are the spec. In short:

- **`amount`** is gross (before withholding), per pre-split share as of
  `ex_date`, in `settlement_currency`. "Pre-split" means per share
  outstanding on `ex_date`: a split after `ex_date` never restates it. It is
  never split- or currency-adjusted.
- **`pay_date`** unset means unknown (not yet announced), never a default
  date. `record_date` unset means unknown too.
- **`dividend_type`** is `REGULAR` or `SPECIAL`. `UNKNOWN_DIVIDEND_TYPE` is
  the proto default and is never written.
- **`as_of`** is knowledge time: when we learned this version of the record.
  It is never an effective date. On a create request a record's own `as_of`
  wins over the request's (see `corporate_action_requests.md`).
- **`settlement_currency`** is a cash security link, as
  `SecurityProto.settlement_currency` (`docs/adr/is_link_pattern.md`).
- Required: `security_id`, `ex_date`, `amount`, `settlement_currency` and a
  known `dividend_type`.

### Units and absent values

Absent means unknown, never 0. A wrapper getter for an optional field returns
empty (`Optional.empty()`, `None`, `undefined`); a getter for a required
field that is unset raises the typed input error naming the field
(`InvalidFieldException`, `ModelValidationError`, `Error::Validation`,
`ModelValidationError` in JS). Decimals keep their scale: `1.50` stays
`1.50`.

### No maths in ledger-models

The wrappers hold getters and serialization only. Raw prices stay as traded
(`ABSOLUTE`, `MARKET` with `CLOSE`). Total-return and split-adjusted series
are computed only in `Valuation.RunPriceSeries` and served only by
`Security.GetPriceSeries`, so the rule lives in one place.
`lm591-proto-comments.sh` fails if a wrapper file names such maths.

## Alternatives rejected

- **A `CorporateActionProto` envelope** with a type enum and optional
  dividend and split fields. Without `oneof` the type and the payload can
  disagree, which needs a validator in four languages. Separate typed records
  cannot carry the wrong fields.
- **A dividend `TransactionTypeProto`.** A dividend is reference data about
  the security, not a ledger transaction of one portfolio; cash postings
  belong to the ledger service.

## Consequences

- Additive only: new file, new messages, `ObjectTypeProto` 18. No existing
  field or value changed (`wire-diff.py`, rule `lm591`).
- Return of capital and spin-offs are not modelled yet. Each is a new record
  and one more repeated field on the corporate-action requests.
- Validation rules beyond required fields (for example `ex_date` on or before
  `pay_date`) are deferred to a models validator.

## LM-676: tax split, dividend credits and return of capital

Accepted (LM-676, filed by Plan LM-674; owner ruling, 23 Dec 2026). Models
and docs only: the crediting job is LS-313, the basis maths LS-314 and the
loader MDI-272.

### Wire shape

Additive only (`wire-diff.py`, rule `lm676`):

```
enum DividendTaxTypeProto { UNKNOWN_DIVIDEND_TAX_TYPE = 0; QUALIFIED = 1; ORDINARY = 2;
                            RETURN_OF_CAPITAL = 3; CAPITAL_GAIN = 4; }
enum DividendTaxSplitStatusProto { UNKNOWN_TAX_SPLIT_STATUS = 0; ESTIMATED = 1; FINAL = 2; }
DividendTaxSplitProto { DividendTaxTypeProto tax_type = 1;
                        DecimalValueProto amount_per_share = 2;
                        DividendTaxSplitStatusProto status = 3; }
DividendProto       { ...; repeated DividendTaxSplitProto tax_splits = 17; }
TransactionProto    { ...; UUIDProto dividend_id = 31; }
MeasureProto        { ...; DIVIDEND_INCOME = 42; }
```

- **`tax_splits`** splits `amount` by tax character. Each `amount_per_share`
  has the units of `amount`: gross, per pre-split share as of `ex_date`, in
  `settlement_currency`. Empty means unknown (not yet published), never all
  `ORDINARY`.
- **The split sums exactly to `amount`** when present. `DividendRules`
  (Java), `dividend_rules` (Python, JS) and `validate_dividend` (Rust) return
  field-level violations: `amount` when it is unset, `tax_splits[i].amount_per_share`
  when a split has none, and `tax_splits` when the sum differs. "Exactly" is
  numeric equality with exact decimal maths in every language (`BigDecimal`,
  `Decimal` in a wide local context, BigInt), never a float: `0.3 + 0.20`
  equals `0.50`, and sums over 28 digits do not round.
  `ledger-models-protos/fixtures/dividend_tax_split_golden_cases.json` pins
  the cases.
- **`status`** says whether the payer's figures are `ESTIMATED` or `FINAL`.
  A later version of the record (a newer `as_of`, same `uuid`) replaces the
  estimate. The status does not change any rule below.

### Crediting rule

A dividend becomes cash in a portfolio as one `DEPOSIT` transaction per
portfolio holding the security on `record_date`:

- quantity = shares held on `record_date` × `amount`, in
  `settlement_currency`;
- `dividend_id` = the `DividendProto`'s `uuid`. Set means "this `DEPOSIT` is
  that dividend's credit"; unset means it is not a dividend credit;
- owed versus paid is `settlement_status`, with no new state: `PENDING` from
  `ex_date` (LS-313's rule) until the cash moves on `pay_date`, then
  `SETTLED`. `settlement_date` is `pay_date` (the estimate while `PENDING`,
  see `cash_settlement_lifecycle.md`). An unknown `pay_date` leaves the credit
  `PENDING` with `settlement_date` unset; `TransactionRules` accepts that row
  because `dividend_id` is set (see "Dividend credits" in
  `cash_settlement_lifecycle.md`). The same row as `SETTLED` still needs a
  `settlement_date`.

### `DIVIDEND_NS`

The credit's `uuid` is deterministic, so the job can run again safely:

```
DIVIDEND_NS = 27b14b6c-3997-47e7-b47f-c9bbb7f7c266
credit uuid = uuidv5(DIVIDEND_NS, <dividend uuid> + <portfolio uuid>)
```

The name is the two UUIDs' canonical lower-case strings, joined with no
separator. The namespace is fixed: never change it, or every credit gets a
new id. It is recorded here only; ledger-models has no constant for it until
a second service has to compute the id.

### Skip if the id exists

The crediting job computes the credit `uuid` and does nothing when a
transaction with that `uuid` already exists. A re-run, or a later version of
the dividend record, never writes a second credit. A changed `amount` is a
correction of the existing credit (a new version with the same `uuid`), not
a new one.

### Return of capital, as modelled

Return of capital is a `RETURN_OF_CAPITAL` tax split on the dividend, not a
separate record or transaction type. Ruling (23 Dec 2026): the tax split
never changes total return.

- **`DIVIDEND_INCOME` includes return of capital.** It counts every cash
  dividend credited, whatever its split. `PROFIT_LOSS` and
  `REALIZED_PROFIT_LOSS` keep the original trade cost, so leaving return of
  capital out of income would lose that cash from total return:
  total return = `PROFIT_LOSS` + `REALIZED_PROFIT_LOSS` +
  `MATURITY_PROFIT_LOSS` + `COUPON_INCOME` + `DIVIDEND_INCOME`.
- **It changes only the tax measures.** It lowers `ADJUSTED_COST_BASIS` by
  its `amount_per_share` for each share held, never below zero, and through
  it `TAX_PROFIT_LOSS`. The excess above the remaining basis is a taxable
  gain: it is already counted as cash in `DIVIDEND_INCOME` and is not added
  to `REALIZED_PROFIT_LOSS`. `UNADJUSTED_COST_BASIS` is unchanged.

The proto comments (`MeasureProto.DIVIDEND_INCOME`,
`MeasureProto.ADJUSTED_COST_BASIS`, `DividendProto.tax_splits`) are the spec.
This supersedes the Consequences line above for return of capital; spin-offs
are still not modelled.

### Rejected

- **A generic corporate-action link** (`kind` plus id) on the transaction:
  the kind and id could disagree, needing one more validator in four
  languages, for one real use today.
- **Leaving return of capital out of `DIVIDEND_INCOME`**: total return would
  drop that cash, because P&L keeps the original cost.
- **A new transaction state for "owed"**: `PENDING` and `SETTLED` already
  say it.
