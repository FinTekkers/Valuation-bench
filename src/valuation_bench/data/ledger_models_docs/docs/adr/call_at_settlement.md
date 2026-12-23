# ADR: The yield of a call exercisable at settlement

## Status

Accepted (LM-556, owner ruling 8 Dec 2026: Option B). Comments, catalogs and golden cases only: no field, enum value or field number is added or changed, and no wrapper or validator changes in any language. It replaces LM-550's open-window rule in `call_schedule.proto` ("the candidate call date is the settlement date"). LM-557 was abandoned as a duplicate; this item owns the rule.

## Context

LM-550 said a `FROM_DATE` or `PAR_CALL` window already open at settlement redeems on the settlement date. That gives zero time to redemption (N = 0), so the yield cannot be solved: a reader returned an error or made up a value. The comments also never said what a `ONE_TIME` call dated on settlement itself does: "before settlement is ignored" left the boundary day open. Apple 3.35% 2027-02-09 (par call from 2026-11-09), settling 2026-12-01, is a real bond in this state.

## Decision

The proto comments are the spec (`CallTypeProto` in `bond/call_schedule.proto`, `call_yields` in `valuation_response.proto`, `YIELD_TO_WORST` and `YIELD_TO_NEXT_CALL` in `measure.proto`, `NO_CALL_AFTER_SETTLEMENT` in `error.proto`). In short, with S the settlement date:

- **Window open at settlement:** a `FROM_DATE` or `PAR_CALL` entry whose `start_date` is on or before S redeems on the **notice date**, S + 30 calendar days, at that entry's price.
- **The window must still be open on the notice date.** It is ignored if the notice date is not before the window's end (the next entry's `start_date`, or `maturity_date` for the last entry).
- **`ONE_TIME` on or before settlement is excluded.** A `ONE_TIME` call dated exactly S gives no entry.
- **Calls starting after settlement work as before.** A `ONE_TIME` call, or a window opening, on any date after S uses its `start_date`, even inside the 30 days (a `ONE_TIME` at S + 10 still gives S + 10).
- `MAKE_WHOLE` is unchanged: never a candidate.
- When no candidate is left, `call_yields` holds maturity only and the summary warns `NO_CALL_AFTER_SETTLEMENT` (code and number unchanged; its comment now covers a window that ends within the notice period).

### The notice date is never rolled

The notice date is unadjusted: S + 30 calendar days even when that is a weekend or holiday. Readers must not roll it to a business day. This keeps the rule free of holiday calendars, and the date is a pricing horizon, not a payment date.

### The 30 days is a convention

A fixed 30 calendar days stands in for each bond's own notice terms (Apple's indenture allows a range). Bond-specific notice periods are not modelled. The owner waived the knowledge-library source requirement for this convention only: golden cases cite `owner-ruling:LM-556-2026-12-08` for the notice date. Their yields still cite the bond-maths knowledge doc by full slug (`fintekkers-horizon__farm-projects-fintekkers-knowledge-bond-maths-c8759be5f1#yield`).

### Example: a step-down whose next step starts inside the 30 days

Settlement 2026-12-01. `FROM_DATE` 2026-06-01 at 102, then `FROM_DATE` 2026-12-20 at 101, maturity 2030-06-01.

- The first window is open at settlement. Its notice date, 2026-12-31, is not before its end (2026-12-20), so it is **ignored**.
- The second window opens after settlement, so it uses its own `start_date`: **2026-12-20 at 101**.
- `call_yields`: 2026-12-20 at 101, then maturity.

### The S / S + 1 jump

A window opening on S redeems on S + 30; one opening on S + 1 redeems on S + 1 (metric 4 keeps today's behaviour for calls after settlement). Accepted: an issuer whose window is already open cannot redeem without notice, while a window opening tomorrow is priced to its first call date as before.

## Golden cases

`ledger-models-protos/fixtures/call_at_settlement_golden_cases.json` holds 3 cases. VS-199 tests its maths against the same case ids:

| Case id | Rule | Expected `call_yields` |
|---|---|---|
| `aapl-3.35-2027-par-call-open` | `PAR_CALL` window open at S = 2026-12-01 | `PAR_CALL` 2026-12-31 at 100, then maturity 2027-02-09; worst is maturity |
| `cb7-one-time-on-settlement` | `ONE_TIME` dated S = 2026-12-15 is excluded | LM-551's 4 cb7 entries, unchanged |
| `cb7-from-date-opens-s-plus-1` | `FROM_DATE` opening S + 1 = 2026-12-16 | `FROM_DATE` 2026-12-16 at 102, then maturity, as before |

None of them is an error or a warning. Yields are COMPOUNDED (`BondInput.yield_convention` default, [yield_convention.md](yield_convention.md)): Apple's published 4.674 uses the STREET final-period convention (VS-177) and is out of scope. A call between coupon dates pays its price plus the coupon accrued to the call date, discounted over its period fraction (the VS-198 redemption cutoff). The LM-551 fixture, `call_yields_golden_cases.json`, is untouched.

## Alternatives rejected

- **A: exclude every call exercisable at settlement.** Simplest, but it drops the likeliest redemption of a premium bond that is callable now, so it overstates yield to worst.
- **C: the next business day after settlement.** No jump at S + 1, but one-day horizons give extreme yields no desk quotes, an issuer cannot redeem without notice, and it needs a holiday calendar.

## Consequences

- valuation-service (VS-199) applies the notice date when it selects candidates. ledger-models selects no dates and solves no yields.
- Nothing changes on the wire, so consumers need no ledger-models upgrade to read responses; only readers that price calls change behaviour.
- `scripts/checks/lm550-proto-comments.sh` pins the notice-date sentence and fails if the old settlement-date sentence returns, so exactly one rule is stated.
