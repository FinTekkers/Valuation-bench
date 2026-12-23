# ADR: MBS pool-month metrics and program conventions

## Status

Accepted (LM-588; Plan LM-354). Additive only:

- `SecurityMetricTypeProto` gains `POOL_FACTOR = 5`, `POOL_WAC = 6`, `POOL_WAM = 7`, `POOL_WALA = 8` and `POOL_CPR_1M = 9`.
- A new enum, `MbsProgramProto` (`UNKNOWN_MBS_PROGRAM = 0`, `UMBS = 1`, `FNMA = 2`, `FHLMC_GOLD = 3`, `GNMA_I = 4`, `GNMA_II = 5`), in `fintekkers/models/security/mbs_program.proto`.
- `MbsExtensionProto` gains `MbsProgramProto program = 10`. Fields 1–9, including `wac = 3`, keep their numbers, names, types and meaning.
- `hierarchy.json` gains the `mbs_program_conventions` section (`schema_version` 1.7) and a `default_day_count` entry `MORTGAGE_BACKED: THIRTY_360_US`.
- A loader in every language: Java `MbsPrograms`, Python `mbs_program`, Rust `mbs_program` and JS `mbs_program`.

The `lm588` rule in `scripts/checks/wire-diff.py` allows exactly these wire additions (`test-fixtures/field-changes/lm-588.json`).

## Context

Agency MBS pools publish one set of readings a month: the pool factor, WAC, WAM, WALA and the one-month CPR. The models had no metric for them, so each service stored them its own way.

The models also could not say which program a pool belongs to, and the program is what fixes the payment delay, the record date and the day count:

- **UMBS has two issuers.** Fannie Mae and Freddie Mac both issue UMBS. `AgencyProto` names an issuer (`FNMA`, `FHLMC`, `GNMA`), so it cannot name UMBS, and a UMBS pool issued by Freddie Mac pays on the UMBS schedule (55 days), not the Gold PC one (45 days).
- **One agency, two delays.** Ginnie Mae I pays after 45 days, Ginnie Mae II after 50. `AgencyProto.GNMA` cannot tell them apart.

So the conventions hang off a new `MbsProgramProto`, not off `AgencyProto`.

## Decision

### The five metrics

Each is a **month-start reading**: the value published for the pool month that contains `observation_date`, in force from the first day of that month. A series has one point per pool month.

| Metric | Units |
| --- | --- |
| `POOL_FACTOR` | a fraction from 0 to 1 (0.8734 = 87.34% of original principal remains) |
| `POOL_WAC` | a **percentage** a year (4.5 = 4.5%) |
| `POOL_WAM` | whole months |
| `POOL_WALA` | whole months |
| `POOL_CPR_1M` | a **percentage** a year (6.2 = 6.2% CPR) |

**`POOL_WAC` is in percent, while `MbsExtensionProto.wac` is a fraction** (0.045 = 4.5%). The two are not interchangeable: a reader moving a value between them multiplies or divides by 100. `wac` keeps its meaning; changing it would redefine an existing field. The rate metrics follow the other security metrics, which state rates as percentages (`EXPENSE_RATIO`).

### The program table

`hierarchy.json` `mbs_program_conventions` has one row per program, keyed by `MbsProgramProto` name:

| Program | `payment_delay_days` | Pays on | `record_date_rule` | `day_count` |
| --- | --- | --- | --- | --- |
| `UMBS` | 55 | 25th | `LAST_BUSINESS_DAY_PRIOR_MONTH` | `THIRTY_360_US` |
| `FNMA` | 55 | 25th | `LAST_BUSINESS_DAY_PRIOR_MONTH` | `THIRTY_360_US` |
| `FHLMC_GOLD` | 45 | 15th | `LAST_BUSINESS_DAY_PRIOR_MONTH` | `THIRTY_360_US` |
| `GNMA_I` | 45 | 15th | `LAST_BUSINESS_DAY_PRIOR_MONTH` | `THIRTY_360_US` |
| `GNMA_II` | 50 | 20th | `LAST_BUSINESS_DAY_PRIOR_MONTH` | `THIRTY_360_US` |

- The table is data. No language hard-codes a delay, record date or day count; the golden cases live in `ledger-models-protos/fixtures/mbs_program_cases.json`.
- `record_date_rule` is a code, not a date. Computing actual record and payment dates needs a business-day calendar and is a later item. The only code today is `LAST_BUSINESS_DAY_PRIOR_MONTH`, the LM-588 metric's wording. Some agency documents define the record date as the last calendar day of that month; if the owner rules that way, the fix is a new code in the rows and the loaders' whitelist.
- Each loader parses the section once, on first use. A broken section is a **state error** (Java `IllegalStateException`, Python `InvalidRegistryError`, Rust `ProductInputError::InvalidRegistry`, JS `Error`): a key that is not an `MbsProgramProto` name or is `UNKNOWN_MBS_PROGRAM`, a delay that is not a positive integer, an unknown `record_date_rule`, a day count that is not a `DayCountConventionProto` name or is `UNKNOWN_DAY_COUNT`, or a row with a missing or extra field.
- The loader does **not** require all five rows at load. A missing row is a typed input error on lookup (next section). The tests assert all five rows ship.

### No hidden defaults

A lookup by security or program raises the **typed input error** (Java `ModelValidationException`, Python `ModelValidationError`, Rust `ProductInputError::Validation`, JS `ModelValidationError`) with a field-level violation when:

- the security is missing, is not `MORTGAGE_BACKED`, or has no `mbs_extension` (field `mbs_extension`);
- `program` is unset or `UNKNOWN_MBS_PROGRAM`, is a number this build does not know, or has no table row (field `mbs_extension.program`).

Nothing falls back to `agency`, to bond conventions, to `default_day_count` or to bullet pricing.

### Two day-count sources

`default_day_count.MORTGAGE_BACKED` and every program row both say `THIRTY_360_US`. **For an MBS the program row wins.** `default_day_count` only serves the generic day-count getter (`Security.getDayCount()` and its counterparts), which now returns `THIRTY_360_US` for an MBS instead of `UNKNOWN_DAY_COUNT`. A test asserts the two sources agree, so an edit to one cannot drift silently.

### Wrappers

Each `MortgageBackedSecurity` wrapper gains a program accessor next to the agency one, and a program-convention accessor that delegates to the loader. The `fromPricerInputs` builders keep their signatures, so **a security they build has no `program`** and its convention lookup raises the typed input error until the caller sets it. Changing those signatures is an API change for a later item.

## Out of scope

CMOs, IOs/POs and TBAs: v1 adds no values for them. Record-date and payment-date calendar maths. Consumers (valuation-service) adopt the loaders in their own items and raise their ledger-models minimum then.

## Consequences

- Proto additions cannot be removed after a release; fix forward (change a row, or deprecate a value in its comment).
- `registry-versioning.md` lists adding the section and a row as minor, and changing or removing a row, or adding a field to a row, as major.
