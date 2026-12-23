# ADR: MBS lot quantity and cost basis

## Status

Accepted (LM-596; Option A, amended by the owner's ruling of 20 Dec 2026). **Comments only: no wire change.**

- The pool's dated factor history is LM-590's `MbsInput.history` (field 10, `repeated PoolMonthProto`: `month`, `factor`, `cpr`, `wala`). This item reuses that field. It adds no `MbsInput` field, renumbers nothing, and leaves 16–19 free. See `docs/adr/mbs_pool_history_and_prepayment.md` for the field itself.
- `TaxLotProto.open_quantity`, `MeasureProto.ADJUSTED_COST_BASIS` and `MeasureProto.UNADJUSTED_COST_BASIS` gain their MBS meaning. Every other asset class's wording is unchanged.
- `ValuationResponseProto.lot_cost_basis` no longer says "MBS has no ADJUSTED_COST_BASIS". It now says the MBS per-lot breakdown is not specified yet; it is still empty for MBS.

## Context

Agency MBS return principal every month, so the face a lot holds shrinks while the lot stays open. Without a shared definition, ledger-service (which keeps the lots) and valuation-service (which computes the basis) would each choose a lot quantity, a basis unit and an amortisation method, and drift. The amortisation also needs the prepayment speed at purchase, which only the pool's factor history can give.

## Decision

The proto comments are the spec. In short:

### Lot quantity

`TaxLotProto.open_quantity` for a `MORTGAGE_BACKED` lot is its **original face**, not its current face. Paydowns do not reduce it. A lot's remaining face is `open_quantity × mbs_extension.current_factor`.

### UNADJUSTED_COST_BASIS

MBS is in the applicability list (`Bond, TIPS, FRN, MBS, Equity, Cash`). The lot fallback applies to MBS lots unchanged: the original-face-weighted purchase price per 100 face.

### ADJUSTED_COST_BASIS for MBS

1. Basis is **per 100 of remaining face**. The valuation-date factor is `mbs_extension.current_factor` (as for `MbsInput.clean_price`), never a history month.
2. **Constant yield** is solved at the lot's purchase price and purchase date (`open_date` plus the settlement lag), with the pool projected at the speed derived from the factor history up to purchase: `cprToPsa` over the `MbsInput.history` months dated before the purchase date. The speed is derived per request and **never stored on the lot**.
3. The premium or discount is amortised **pro rata to principal repaid**.
4. A **retrospective catch-up** is booked in the **current period**; earlier periods are never restated.
5. Basis is **0 at full paydown**.
6. **Fewer than 3 monthly factors** dated before the lot's purchase date is a typed input error naming `history`. A month with `factor` unset does not count toward the 3.

Aggregation keeps the existing formula, `sum(open_quantity_i × acb_i) / sum(open_quantity_i)`. It weights by original face and averages a per-100-remaining-face figure; every lot in one pool shares `current_factor`, so this equals weighting by remaining face.

**Status: contract only.** valuation-service does not compute MBS basis yet (VS-71). Until it does, the measure is absent for MBS, never 0.

### Absent versus 0

An unset `PoolMonthProto.factor` stays unset in every language: the generated presence checks (`is_none()`, `hasFactor()`, `HasField("factor")`) report it as absent, and no wrapper defaults it to 0 or 1. Round-trip tests in Rust, Java, Python and JS pin this. A factor of 0 is a real value: full paydown.

## Options rejected

- **A new `PoolFactorObservation` message on `MbsInput` field 10.** The original plan. LM-590 merged first with `history = 10`, which already carries a dated factor; a second history would duplicate it. Owner ruling, 20 Dec 2026.
- **Reusing `SecurityMetricPointProto`.** Generic names (`observation_date`, `value`), no unit, and it ties the valuation request to the security-metric package.
- **A models validator for the 3-factor and ordering rules now.** The 3-factor rule needs lot purchase dates from `CostBasisInput`, and "monthly" needs its own spec. It is a follow-up item; until then each service enforces the comment.
- **Storing the purchase speed on the lot.** It is derivable from the history on every request, and a stored copy could disagree with it.

## Not decided here

- The MBS per-lot breakdown (`CostBasisInput.include_lot_breakdown`, `ValuationResponseProto.lot_cost_basis`): still empty for MBS.
- `MbsInput.history` ordering: LM-590's comment ("order is not significant") stands. Rule 6 counts months by date, so it does not depend on order.
