# ADR: Maturity P&L and coupon income measures

## Status

Accepted (LM-668; Plan US-441, Option A). Contract first: ledger-models adds
the two measures, their specs, their catalog entries and shared golden cases.
ledger-service computes them in LS-306. Additive only:

- `MeasureProto.MATURITY_PROFIT_LOSS = 40` and `MeasureProto.COUPON_INCOME = 41`.
- `ErrorCode.LOT_INCOMPLETE = 10` and `ErrorCode.SECURITY_TERMS_INCOMPLETE = 11`.

No value is renumbered, renamed or removed. The `MeasureProto` gap at 6 and
reserved 31 are not reused. `scripts/checks/wire-diff.py` rule `lm668` allows
exactly these four additions (`test-fixtures/field-changes/lm-668.json`).
`PROFIT_LOSS` and `REALIZED_PROFIT_LOSS` keep their meaning and their comments.

## Context

When a bill or note matures, nothing reports the gain from par over cost:
`REALIZED_PROFIT_LOSS` is sales only, and `PROFIT_LOSS` covers only what is
still held. Coupons received are booked as child cash (LM-493 decision 5) and
are reported by no measure. The Fed P&L page (US-441) needs both figures, and
needs the parts of a position's return to add up.

## Decision

The `measure.proto` comments are the spec. In short:

### `MATURITY_PROFIT_LOSS`

- **Par minus clean cost** on lots closed by `TransactionTypeProto.MATURATION`:
  Σ (100 / 100 − lot_price_j / 100) × matured_quantity_j. `lot_price_j` is
  the lot's clean price (`TaxLotProto.price`), as in `REALIZED_PROFIT_LOSS`.
- **Sign:** positive when par exceeds cost. A bill bought at 99, face
  1,000,000, matures at +10,000.
- **TIPS:** par is redeemed at `max(IndexRatio(maturity), 1)`, the deflation
  floor `PRESENT_VALUE_CASHFLOWS` already uses; the cost is scaled by the
  index ratio at the lot's settlement date. A reviewer may change the floor
  rule before merge; it is in one comment paragraph and this one.
- **No matured lots:** 0, a computed value. **Missing input:** unset, with
  `LOT_INCOMPLETE` or `TIPS_NO_CPI`. **`TAX_LOT` view:** unset, with
  `UNSUPPORTED_IN_VIEW`.

### `COUPON_INCOME`

- **Cumulative** from the first trade to the as-of date, including lots since
  closed, in the `TRANSACTION` view.
- **Coupon window:** a lot receives coupon `c` when
  `S_i < c <= min(C_i, as_of)`. `S_i` is the lot's settlement date, as in
  `PROFIT_LOSS`; `C_i` is the settlement date of the sale or maturity that
  closes it (a maturity settles on the maturity date). Ownership follows
  settled face, as in `principal_paydown_pattern.md`: a purchase settling on
  `c` does not receive it; a sale or maturity settling on `c` does.
- Each coupon is face held × coupon per unit × index ratio (TIPS; 1
  otherwise). FRN coupons use the actual fixing from `FrnInput.fixings`.
- **The accrued transfer.** When a sale or maturity closes a lot, the accrued
  interest paid at its purchase comes off and any accrued interest received at
  its sale goes on.
- **Bill and STRIPS:** 0, a true value, with no warning.
- **Missing input:** unset, with `SECURITY_TERMS_INCOMPLETE`,
  `LOT_INCOMPLETE`, `FRN_NO_FIXING` or `TIPS_NO_CPI`.

### The four-part identity

`PROFIT_LOSS` is full market value minus full cost (LM-519): while a lot is
held, it already carries the accrued interest paid at purchase as a loss.
`REALIZED_PROFIT_LOSS` and `MATURITY_PROFIT_LOSS` are clean. Moving that
accrued into `COUPON_INCOME` when the lot closes makes

    COUPON_INCOME + PROFIT_LOSS + REALIZED_PROFIT_LOSS + MATURITY_PROFIT_LOSS

the position's total return, whether the lot is held or closed. Example: a 4%
semiannual note, face 1,000,000, bought at 100 halfway through a coupon
period, paying 10,000 accrued. On the next coupon date:

| | `COUPON_INCOME` | `PROFIT_LOSS` | `REALIZED_PROFIT_LOSS` | `MATURITY_PROFIT_LOSS` | Sum |
| --- | --- | --- | --- | --- | --- |
| Held | 20,000 | −10,000 | 0 | 0 | 10,000 |
| Matures that day | 10,000 | 0 | 0 | 0 | 10,000 |

**Hard rule for LS-306:** the identity only holds if `COUPON_INCOME` uses
exactly the `AccruedInterest` that `PROFIT_LOSS` uses: the same day count, the
same settlement date `S_i`, the same rounding to cents and, for TIPS, the same
index-ratio scaling. ledger-service must compute both from one function.

### Never folded

Neither measure is ever part of `PROFIT_LOSS` or `REALIZED_PROFIT_LOSS`.
Coupons stay out of `PROFIT_LOSS` (LM-493 decision 5). `REALIZED_PROFIT_LOSS`
stays sales only.

### Catalog

Both entries list `applies_to: ["GOV_BOND", "CREDIT_BOND"]`, which covers
TBILL, STRIPS, TIPS and TREASURY_FRN through `hierarchy.json`. Both are
`computed_by: ledger-service` and `implemented: false`, so `MeasureSupport`
answers `NOT_IMPLEMENTED` on a bond until LS-306 ships. `COUPON_INCOME`
depends on `BILL_FIXINGS` too, for FRN fixings.

## Why contract first, and `d900bf4`

`d900bf4` (tag `deploy-pnl-revert-20261220`) reverted LM-585's catalog change.
LM-585 had set `PROFIT_LOSS` and `PROFIT_LOSS_PERCENT` to `computed_by:
ledger-service` while ledger-service still asked valuation-service for per-lot
P&L. valuation-service follows the catalog, so its next build would have
refused those requests and broken tax-lot P&L.

This change cannot repeat that. No existing entry's `computed_by` or
`implemented` changes. Both new entries are `implemented: false`, and
`ProductInputs.measuresForInputType` lists only `implemented: true`,
`computed_by: valuation-service` entries, so valuation-service never sees
them. Nothing requests them until LS-306 ships and flips `implemented`.

## Consequences

- **Accepted gap.** ledger-models ships no calculator for these measures. The
  golden cases (`test-fixtures/golden/lm-668.json`) are checked against a
  test-only oracle written from the proto formulas. LS-306 runs the same
  fixture against the real calculator as its acceptance test.
- Older readers see 40, 41, 10 and 11 as unknown enum values.
- **Follow-up.** The `PROFIT_LOSS` comment still says `computed_by` "stays
  valuation-service until LM-622", while the catalog already says
  `ledger-service`. This item leaves that comment unchanged; the next change
  to that comment fixes it (owner, LM-668).

## Alternatives considered

- **B: a shared calculator in all four languages.** Rejected: about three
  times the effort for one consumer, and it would duplicate valuation-service's
  day-count and schedule logic.
- **C: valuation-service computes coupon income per period.** Rejected: it
  widens the valuation inputs, ties the release to the valuation-service
  deploy order (the `d900bf4` risk) and splits the P&L measures across two
  owners.
