# ADR: PRINCIPAL_PAYDOWN transaction type

## Status

Accepted (LM-589; Plan LM-354). The proto values shipped with the enum-only branch `feat/principal-paydown-tx-type`, already in `main`; LM-589 supersedes that branch rather than merging it again. LM-589 adds:

- Java `TransactionType.PRINCIPAL_PAYDOWN` and `PRINCIPAL_PAYDOWN_OFFSET`, round-tripping 7 and 8. A Java build now decodes them to these constants instead of keeping the raw wire number. `Transaction.addCashImpact` gives a paydown one cash child: its `PRINCIPAL_PAYDOWN_OFFSET`, the cash inflow child of the paydown, for the face returned at par (LM-603; LM-589 had built a `DEPOSIT` child, and a `WITHDRAWAL` child for the offset, as for the maturation pair).
- The shared paydown-amount helper in all four languages (below).
- The generator and the record-date rule (below).

Additive only: no existing `TransactionTypeProto` value changes number.

## Context

Several distinct instruments share an identical economic event: the issuer returns part of the holder's principal without a market trade. Today, the platform has no transaction type that captures this — loaders work around the gap by emitting `SELL` (which conflates market sales with non-market principal returns) or `MATURATION` (which implies the security has fully extinguished).

Instruments affected:

| Instrument | Event |
|---|---|
| **MBS pass-through** | Monthly principal pass-through from mortgage paydowns; security continues, face decreases |
| **Amortizing bonds** | Scheduled sinking-fund principal payments through the bond's life |
| **PE / closed-end funds** | LPs receive "return of capital" distributions as the fund harvests investments |
| **Perpetual / partial-call bonds** | Issuer partially calls the bond, returning principal but leaving the security live |

In all four cases the holder's position notional decreases by the returned amount, no counterparty trades on a market, and no P&L is realized at the principal-return event (the cost basis per unit of remaining face is unchanged).

The current platform shortcut — emitting `SELL` for these events — has two concrete failure modes:

1. **Tie-out drift**: a SOMA MBS book recorded as SELL transactions reads as ~3× over the NYFed published face value, because every paydown gets a SELL while only the original purchases get BUYs. The history aggregates as "we sold more than we hold" even though SOMA never sold an MBS. (Observed in `status/soma_mbs_tieout_summary_20260527.md`.)
2. **False P&L realization**: tax-lot and realized-P&L code paths treat SELL as a market exit and try to compute gain/loss against the security's then-market price. For principal returns at par, this manufactures phantom P&L.

`MATURATION` is also wrong: it signals the security has terminated, which is true at the *final* paydown but not the dozens of partial ones along the way.

Issue [#321](https://github.com/FinTekkers/second-brain/issues/321) tracks the loader-side correction; this ADR formalizes the type itself.

## Decision

Introduce two new values on `TransactionTypeProto`:

```proto
PRINCIPAL_PAYDOWN=7;
PRINCIPAL_PAYDOWN_OFFSET=8;
```

The pair mirrors the existing `MATURATION` / `MATURATION_OFFSET` shape:
- `PRINCIPAL_PAYDOWN` is the security leg — face decreases by `quantity`.
- `PRINCIPAL_PAYDOWN_OFFSET` is the cash leg — the offsetting cash credit, attached as a child transaction.

Unlike `MATURATION_OFFSET`, which is a second security leg with its own cash child, `PRINCIPAL_PAYDOWN_OFFSET` is itself the cash inflow child of a paydown. Java and JS `createCashTransaction` build it for a `PRINCIPAL_PAYDOWN`. For an offset parent on a non-cash security, Java keeps its pre-LM-603 `WITHDRAWAL` child at par (that shape fails `TransactionRules.validate`), and JS refuses it, as before, now with a typed input error on `transaction_type`. Python and Rust have no cash-child builder.

### Shape rule (LM-603)

`TransactionRules.validate` (Java), `transaction_rules.validate` (Python, JS) and `validate_transaction` (Rust) check every `PRINCIPAL_PAYDOWN`, at any level of `child_transactions`: exactly one `PRINCIPAL_PAYDOWN_OFFSET` child, on a cash security, with quantity equal to the paydown's, compared by value (`100` equals `100.00`). `object_id` is the paydown's UUID. The violations, with the same message prefix in every language:

| Shape | Field | Message prefix |
|---|---|---|
| No offset child | `child_transactions` | `missing principal paydown offset` |
| Each offset after the first | `child_transactions[i]` | `second principal paydown offset` |
| Offset with no security, or an inline non-cash one | `child_transactions[i].security` | `principal paydown offset not on cash` |
| Offset quantity unset or different | `child_transactions[i].quantity` | `principal paydown offset quantity differs from the paydown` |

- The quantity check is skipped when the paydown's own quantity is unset.
- An offset whose security is a **link** is accepted. This is a separate exemption, not the `isCash` rule: `isCash` counts a link as not cash, but a pure validator cannot fetch the security to check it. A link offset still counts as present for the missing-offset check.
- Two inline-cash offsets also trigger the existing `second cash child` violation on the same `child_transactions[1]`, reported before the paydown one. Both are returned; services must not de-duplicate by field.
- A stored paydown with the pre-LM-603 `DEPOSIT` child now gets the missing-offset violation. Decoding still succeeds: the `Transaction` constructors do not validate.

### Semantic distinctions

| Type | Security leg | P&L event | Cost basis effect | Terminal? |
|---|---|---|---|---|
| `SELL` | Face reduces | Yes — realize gain/loss vs. market price | Releases proportional cost basis as realized | No |
| `MATURATION` | Face → 0 | Usually no (par return) | Releases all remaining cost basis | **Yes** |
| `PRINCIPAL_PAYDOWN` | Face reduces | **No** | **Unchanged unit cost**; total cost basis decreases proportionally | No |

The cost-basis behavior is the load-bearing distinction:
- After a `SELL` of half a position, average unit cost may shift (FIFO/LIFO/average dictate which lots were closed).
- After a `PRINCIPAL_PAYDOWN` of half the face, the average unit cost is unchanged — every remaining unit cost the same as before, since principal was returned at par.

### Paydown amount

The face returned when a security's factor drops from `F_old` to `F_new` is:

```
amount = current_face × (F_old − F_new) / F_old      (= current_face × (1 − F_new / F_old))
```

- `current_face` is the face held before the paydown (original face × `F_old`).
- Decimal maths only. The product is exact; the one division is rounded to 12 decimal places, HALF_EVEN, then trailing zeros are stripped. The order is fixed so every language rounds once, at the same place.
- Typed input errors, never a default: a missing input, `F_old <= 0`, `F_new < 0` or `F_new > F_old` raises the language's input error naming `current_face`, `old_factor` or `new_factor`. Services map it to `INVALID_ARGUMENT`.

The formula lives only in this helper; services call it and never copy it:

| Language | Helper | Input error |
|---|---|---|
| Java | `common.models.transaction.PrincipalPaydown.amount` | `InvalidFieldException` |
| Python | `fintekkers.wrappers.models.principal_paydown.principal_paydown_amount` | `ModelValidationError` |
| Rust | `fintekkers::wrappers::models::principal_paydown::principal_paydown_amount` | `Error::Validation` |
| JS | `node/wrappers/models/transaction/principal_paydown.ts` `principalPaydownAmount` | `ModelValidationError` |

Golden cases, worked by hand and shared by all four test suites: `ledger-models-protos/fixtures/principal_paydown_golden_cases.json`. Example: 1,000,000 face, factor 0.85 to 0.80, returns 1,000,000 / 17 = `58823.529411764706`.

### Generator

The **factor-change paydown generator** is the one producer of `PRINCIPAL_PAYDOWN` transactions. When a security's published factor moves from `F_old` to `F_new` (for MBS, `MbsExtensionProto.current_factor`), it emits, for each position in the security:

1. A `PRINCIPAL_PAYDOWN` whose `quantity` is the helper's amount for that position's `current_face`, `F_old` and `F_new`, with price 100 (par).
2. Its `PRINCIPAL_PAYDOWN_OFFSET` cash child for the same amount.

The generator needs positions, so it runs in the service that owns them (ledger-service), as a follow-on item. It calls the helper; it never recomputes the amount. A factor change with any input missing (no `F_old`, no `F_new`, no record date) emits nothing and returns `INVALID_ARGUMENT`; it never falls back to a bullet (pay-at-maturity) schedule. Loaders stop emitting `SELL` for paydowns and leave the transactions to the generator.

### Record-date rule

A paydown belongs to the holder of record:

- `current_face` is the position's **settled** face at the close of the factor's **record date**. A trade that settles after the record date does not share in that paydown; one that settles on or before it does.
- The `PRINCIPAL_PAYDOWN` has `trade_date` = the record date (the face drops then) and `settlement_date` = the payment date (the cash arrives then). Its offset carries the same dates.
- The record date and the payment date come with the factor. If either is missing the generator returns `INVALID_ARGUMENT`; neither is derived from a default lag.

### Consumer obligations

Implementations across services must, at minimum:

1. **P&L paths** must treat `PRINCIPAL_PAYDOWN` as a zero-P&L event and reduce the position's face by the transaction's `quantity` without triggering tax-lot realization.
2. **Position aggregators** must subtract `PRINCIPAL_PAYDOWN.quantity` from the security's net face, mirroring how they subtract `SELL.quantity`.
3. **Cost-basis calculators** must reduce total cost basis proportionally (`new_cost = old_cost * (1 - paydown_face / pre_paydown_face)`), preserving per-unit cost. The paydown face itself comes from the shared helper above.
4. **Cash accounting** must treat the paired `PRINCIPAL_PAYDOWN_OFFSET` as the cash inflow, same way they treat `MATURATION_OFFSET`.

These behaviors are not enforced by the enum or the helper alone — consumer wiring and the generator are follow-ons. Until consumers implement the type, loaders should not emit it: a `PRINCIPAL_PAYDOWN` written today would be ignored or mishandled by downstream code paths.

## Consequences

**Positive**
- Loaders can stop conflating market sales with non-market principal returns ([#321](https://github.com/FinTekkers/second-brain/issues/321)).
- Tie-outs against issuer-published face values (NYFed SOMA, bond trustee reports, GP capital-account statements) become possible.
- P&L for amortizing instruments matches reality — no phantom gains/losses from par-priced paydowns.

**Negative**
- Existing loaders that emit `SELL` for paydowns must be migrated. The MBS loader is the immediate user; amortizing-bond loaders and PE-capital-call/return loaders are downstream consumers.
- Historical data already loaded as `SELL` for paydowns must be reclassified — a separate migration script, not in scope for this ADR.

**Neutral**
- The enum addition is wire-compatible with existing consumers — old code that switches on `TransactionTypeProto` will simply not match `PRINCIPAL_PAYDOWN` until they're updated, which is a feature not a bug (forces explicit handling).

## Out of scope

- Consumer wiring (ledger-service P&L, position aggregators, cash accounting) and the generator itself. Separate PRs per service.
- Migration of historical `SELL`-tagged paydowns to `PRINCIPAL_PAYDOWN`. Separate one-shot.
- Loader changes (MBS, amortizing bonds, PE distributions). [#321](https://github.com/FinTekkers/second-brain/issues/321) covers the MBS case.
- Catalog hierarchy.json updates if any product type's tagging changes — not believed to be required.

## References

- Issue [#321](https://github.com/FinTekkers/second-brain/issues/321): MBS distinguish principal paydown from active sale
- `status/soma_mbs_tieout_summary_20260527.md`: empirical evidence that SELL-as-paydown produces ~3× over-count vs source-of-truth NYFed face values
- `docs/adr/is_link_pattern.md`: precedent ADR shape
