# ADR: Credit spread measures — Z_SPREAD, G_SPREAD, CS01 and the benchmark curve

**Status:** Accepted
**Date:** 2026-12-19
**Item:** LM-584 (filed by Plan LM-568)

## Context

valuation-service is about to build a Z-spread solver (VS-227, VS-228).
ledger-models had no `Z_SPREAD`, `G_SPREAD` or `CS01` measure and no agreed
Treasury curve: `BondInput.benchmark_curve` said only "When omitted, Z-spread
is not computed", and `SecurityBasedCurveInput` named a bootstrap but no
compounding, day count, interpolation or error cases. Without a contract each
service and language would pick its own curve, units and callable handling,
and the numbers would differ.

The proto comments are the spec (project rules, "Models first"). This item
writes that spec; it ships no calculator code. The catalog lists the three
measures with `implemented: false` until valuation-service computes them.

## Decision: enum values

`MeasureProto` gains `Z_SPREAD = 36`, `G_SPREAD = 37` and `CS01 = 38`,
appended after `REALIZED_PROFIT_LOSS = 35`. LM-585 merged first and took
`35`, the number this item was planned with; a released number is never
moved, so these three take the next free numbers. No existing value changes,
and `31` stays reserved (LM-514). The wire change
is these three values only; `wire-diff.py` rule `lm584` allows exactly them.
`YIELD_TO_MATURITY`, `DV01`, `DISCOUNT_MARGIN` and `SPREAD_DURATION` keep
their meaning and values.

## Decision: curve

The curve is `BondInput.benchmark_curve`, a `SecurityBasedCurveInput`. Its
comment is the full spec; no field is added or renumbered on it or on
`BondInput`:

- Prices: each point's dirty price is its clean price plus accrued at
  `reference_date`, per 100 face.
- Time: ACT/365F (Actual/365 Fixed) years from `reference_date`.
- Zero rates: continuously compounded; discount factor `exp(−r(t) × t)`.
- Bills (`TBILL`, no coupon) are zero points: `r(T) = −ln(P_dirty / 100) / T`.
  `SecurityCurvePoint.security` therefore allows a bill as well as a
  fixed-coupon bond.
- Bootstrap: shortest-first; each coupon point solves its own zero rate on the
  zeros already solved.
- Interpolation: linear in zero rate. Extrapolation: flat at both ends.
- Point order: strictly ascending by `maturity_date`. The engine never
  re-sorts.
- Errors, each `INVALID_ARGUMENT` naming the field, when one of the three
  measures is requested: a missing curve (`benchmark_curve`), fewer than 2
  points, a duplicate maturity, or points out of order
  (`benchmark_curve.points`).

This is QuantLib's `PiecewiseLinearZero` with `Actual365Fixed` and
`Continuous`. QuantLib extrapolates linearly past the last pillar by default;
the contract is flat, so an implementation must clamp.

The curve requirement lives on each measure (its `Curve:` line and the
catalog's `depends_on: ["DIRTY_PRICE", "TREASURY_PRICES"]`), not on the
product: `BOND` keeps `requires: []` in `hierarchy.json`, because every other
bond measure is computed without a curve.

## Decision: Z_SPREAD time base and price basis

`Z_SPREAD` discounts each flow at `r(t_i) + z` with `t` from the curve's
`reference_date`, then divides by the settlement discount factor at the same
spread, so the price is as of settlement whatever the curve date. That is what
QuantLib's `BondFunctions::zSpread` does (NPV at the settlement date on a
`ZeroSpreadedTermStructure`). When `reference_date` equals settlement the
divisor is 1. Flows and `DIRTY_PRICE` are both per 100 face. The spread is a
continuously compounded rate on ACT/365F, the curve's own basis.

## Decision: G_SPREAD basis

`G_SPREAD = YIELD_TO_WORST − r_f(T_w)`, where `r_f` is the curve's zero rate at
the workout date converted from continuous to the bond's coupon compounding:
`f × (exp(r / f) − 1)`. Zero-coupon bonds use `f = 1`, matching the annual
compounding of `YIELD_TO_MATURITY`'s zero-coupon form (LM-580). QuantLib:
`YieldTermStructure::zeroRate(date, Actual365Fixed, Compounded, f)`.

Converting puts both terms on the same compounding, so the spread is not
polluted by a convention gap (about 6bp at 5% between continuous and
semi-annual). It also uses the one curve this item defines, so no second
interpolation scheme is needed.

Not chosen: `YIELD_TO_WORST` minus the yield-to-maturity of the benchmark
points, interpolated linearly in maturity to the workout date. It matches some
screen conventions, but it needs a second interpolation on par yields that
nothing else in the contract uses, and it gives a different number from the
same inputs.

## Decision: CS01

`CS01 = (PV(z − 1bp) − PV(z + 1bp)) / 2 × face`, with `PV` per unit of face on
`Z_SPREAD`'s workout flows and the curve held fixed. Units are dollars per
basis point and the sign is positive for a long position, the same as `DV01`,
so the two risk numbers can be read side by side. QuantLib: reprice with
`CashFlows::npv` on a `ZeroSpreadedTermStructure` at `z ± 1bp`. The bump never
changes the workout date. VS-227 already assumed this form.

Not chosen: a one-sided bump quoted per 100 face. It is less accurate (first
order only) and its units would differ from `DV01`.

## Decision: callable rule

The three measures follow `YIELD_TO_WORST` exactly, and each comment states
the rule in full:

- Callable: the YTW workout flows, to `ValuationResponseProto.yield_to_worst_date`
  at that candidate's redemption price.
- No call left after settlement: the maturity flows, with the warning
  `NO_CALL_AFTER_SETTLEMENT`.
- Callable with an empty or make-whole-only `call_schedule`: the measure is
  absent and `summary.errors` gets `CALLABLE_WITHOUT_SCHEDULE`. Never a silent
  fallback to the maturity flows.
- Not callable: the maturity flows.

The item text said a callable bond with no workout would return
`UNIMPLEMENTED`. The `YIELD_TO_WORST` contract says the measure is absent with
`CALLABLE_WITHOUT_SCHEDULE`, and the contract wins: a service would otherwise
need two callable rules for one bond. `UNIMPLEMENTED` is not used. The
`error.proto` comments on `CALLABLE_WITHOUT_SCHEDULE` and
`NO_CALL_AFTER_SETTLEMENT` now name the three measures.

## Decision: applicability

The catalog lists `CORP_BOND`, `MUNI_BOND` and `AGENCY` by name, not their
parent `CREDIT_BOND`. `CREDIT_BOND` also parents the planned
`CONVERTIBLE_BOND` and `COCO`, whose embedded options make a plain Z-spread
misleading; they are unsupported in v1, and each entry's `model_assumptions`
says so. Tests in all four languages check that no entry covers them through
the parent chain.

`depends_on` is `["DIRTY_PRICE", "TREASURY_PRICES"]`. `G_SPREAD` also uses
`YIELD_TO_WORST` and `CS01` uses `Z_SPREAD`; `model_assumptions` names those.

## QuantLib references

- Curve: `PiecewiseLinearZero` (`ZeroYield`, `Linear`), `Actual365Fixed`,
  `Continuous`, flat extrapolation.
- `Z_SPREAD`: `BondFunctions::zSpread` (`Continuous`, `Actual365Fixed`) on the
  workout flows.
- `G_SPREAD`: `YieldTermStructure::zeroRate(workout date, Actual365Fixed,
  Compounded, f)`, with `YIELD_TO_WORST` from `BondFunctions::yield`.
- `CS01`: `CashFlows::npv` on `ZeroSpreadedTermStructure` at `z ± 1bp`.

## Stale branch

`origin/bot/valuation-calculator-zspread` (10 commits, tip `6196a972`, about
6,500 lines, all in a `valuation-calculator-rust/` crate): **salvaged and
closed**. The crate is calculator code, which belongs in valuation-service, so
none of it lands here. Spec text taken from it, each item checked against the
decisions above:

- Z-spread definition (`bond/zspread.rs`): the constant `z` over the curve such
  that discounting at `r(t_i) + z` reproduces the dirty price, each flow at
  `exp(−(r(t_i) + z) × t_i)`. Kept.
- Continuously compounded zero rates and ACT/365F curve time (`curve/mod.rs`).
  Kept.
- Strictly ascending tenors, with an error when they are not
  (`curve/error.rs`). Kept as the point-order rule.
- Flat extrapolation beyond the curve ends (`curve/interpolation.rs`). Kept.
- Not kept: log-linear interpolation on discount factors (the branch's
  `zero_rate`); the contract is linear in zero rate, QuantLib's
  `PiecewiseLinearZero`.
- Not kept: bootstrapping from par rates; the contract bootstraps from
  security prices, with bills as zero points.

The remote branch is deleted once the PR reviewer agrees.

## Consequences

- valuation-service implements the three measures (VS-227, VS-228) to these
  comments, and flips `implemented` to `true` in the catalog when it ships.
- Until then `measure_support` answers not-implemented for the three measures
  on `CORP_BOND`, `MUNI_BOND` and `AGENCY` and not-applicable elsewhere, in
  every language.
- `scripts/checks/lm584-proto-comments.sh` fails if a comment loses a rule
  stated here, or if a hand-written wrapper starts computing the measures.

## Switch-on (LM-586, 21 Dec 2026)

valuation-service computes the three measures (VS-226, VS-227, VS-228), so
the catalog sets `implemented: true` on `Z_SPREAD`, `G_SPREAD` and `CS01` in
all five `measures.json` copies. Nothing else in the three entries changes:

- `applies_to` stays the explicit `["CORP_BOND", "MUNI_BOND", "AGENCY"]`,
  never `CREDIT_BOND`.
- `model_assumptions` still says `CONVERTIBLE_BOND and COCO: unsupported in
  v1`. Both stay `planned` in `hierarchy.json`, with no `ProductTypeProto`
  value, so no entry covers them.
- No proto change. `YIELD_TO_MATURITY`, `DV01`, `DISCOUNT_MARGIN` and
  `SPREAD_DURATION` keep their meaning and values.

`measure_support` now answers `SUPPORTED` for the three measures on
`CORP_BOND`, `MUNI_BOND` and `AGENCY`, and `NOT_APPLICABLE` on every other
leaf, `TREASURY_FRN` included. `measures_for_input_type("bond")` gains them.

The same release switches on MBS risk (owner ruling, 21 Dec, after VS-231's
calculators): `CONVEXITY`, `MODIFIED_DURATION` and `DV01` drop
`not_implemented_for: ["MORTGAGE_BACKED"]` (docs/adr/measure_support.md),
and `WEIGHTED_AVERAGE_LIFE` becomes `implemented: true`. `DV01`'s entry
changes only there: its formula, units and Bond, TIPS and FRN rules are
unchanged. An `MbsInput` whose request asks only for `WEIGHTED_AVERAGE_LIFE`
needs no price, because WAL is price-independent:
`checkProductInput` / `check_product_input` take the request's measures, and
`ValuationRequests.typed` passes them (docs/adr/mbs_pool_history_and_prepayment.md).
