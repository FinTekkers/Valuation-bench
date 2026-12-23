# ADR: Opt-in per-lot cost-basis breakdown on the valuation response

## Status

Accepted (LM-574; Plan LM-570). Additive only:

- `CostBasisInput.include_lot_breakdown = 3` (`bool`) in `product_inputs.proto`.
- New message `LotCostBasisProto` in `valuation_response.proto`: `uint32 lot_index = 1`, `DecimalValueProto adjusted_cost_basis = 2`, `DecimalValueProto unadjusted_cost_basis = 3`.
- `ValuationResponseProto.lot_cost_basis = 80` (repeated `LotCostBasisProto`).

No field is renumbered, renamed, retyped or removed. `TaxLotProto` keeps exactly its three fields, and the weighted `MeasureProto.ADJUSTED_COST_BASIS` text and formula are unchanged. `scripts/checks/wire-diff.py` rule `lm574` allows exactly these additions (`test-fixtures/field-changes/lm-574.json`); rule `lm364` still holds `TaxLotProto` to fields 1-3.

## Context

A valuation returns one `ADJUSTED_COST_BASIS` per position: the quantity-weighted average over the holding's open lots (LM-364, [amortisation_elections.md](amortisation_elections.md)). valuation-service already computes each lot's `acb_i` on the way to that average, but drops it. ledger-service cannot show cost basis lot by lot, so its tax-lot views have nothing to display.

This item changes only the contract. valuation-service fills the list in its own later item; ledger-service sets the flag.

## Decision

The `product_inputs.proto` and `valuation_response.proto` comments are the spec. In short:

```proto
message CostBasisInput {
  ...
  bool include_lot_breakdown = 3;
}

message LotCostBasisProto {
  uint32 lot_index = 1;
  fintekkers.models.util.DecimalValueProto adjusted_cost_basis = 2;
  fintekkers.models.util.DecimalValueProto unadjusted_cost_basis = 3;
}

message ValuationResponseProto {
  ...
  repeated LotCostBasisProto lot_cost_basis = 80;
}
```

- **Opt-in.** `include_lot_breakdown` defaults to `false`. Unset, nothing new is written: requests and responses serialize byte-identical to before (`test_lm574_flag_unset_wire.py`).
- **`lot_index`** is zero-based and follows the request's lot order: entry `k` describes `CostBasisInput.lots[k]`.
- **Closed lots are left out.** A lot whose `open_quantity` is unset or zero has no entry, so indices can have gaps.
- **`adjusted_cost_basis`** is the lot's `acb_i` from `ADJUSTED_COST_BASIS`, in the same units. For TIPS it is nominal: `real_acb_i * IndexRatio(valuation date)`.
- **`unadjusted_cost_basis`** is the lot's `TaxLotProto.price`, passed through. For TIPS it is the real price. It is not reconciled to the `UNADJUSTED_COST_BASIS` measure. That measure passes through the input price when one is sent, and only otherwise weights the open lots' prices (LM-572).
- **Reconciliation.** `ADJUSTED_COST_BASIS = sum(open_quantity_i * adjusted_cost_basis_i) / sum(open_quantity_i)` over the entries, with `open_quantity_i` read from `CostBasisInput.lots[lot_index]`. For TIPS, `IndexRatio` is a common factor and comes out of the sum, so the identity is exact.
- **All-or-nothing.** The list holds every open lot when `ADJUSTED_COST_BASIS` is present, and is never partial. It is empty when the flag is `false`, for MBS, or when `ADJUSTED_COST_BASIS` is absent (no open lots, missing data). The breakdown adds no error or warning of its own.
- 80 starts a new block after `call_yields = 70` and `yield_to_worst_date = 71`, matching the 20/30/.../70 spacing.
- The entry message sits beside its repeated field in the response file, as `CallYieldProto` does.

### Products

- **In:** Bond (`TREASURY_NOTE`, `TREASURY_BOND`, `SOVEREIGN_BOND`, `CORP_BOND`, `AGENCY`, `MUNI_BOND`, `TBILL`, `STRIPS`), TIPS, and FRN (`TREASURY_FRN`; SOFR and FED_FUNDS FRNs). These are the `BondInput`, `TipsInput` and `FrnInput` products that `ADJUSTED_COST_BASIS` applies to.
- **MBS is out.** `MbsInput.cost_basis` shares `CostBasisInput`, so the flag exists there, but it is ignored: `ADJUSTED_COST_BASIS` does not list `MORTGAGE_BACKED`, so there is no weighted figure to reconcile to. Bringing MBS in is a separate item that first adds it to that measure. LM-596 has since added the MBS rules to `ADJUSTED_COST_BASIS` (`docs/adr/mbs_cost_basis.md`); the MBS breakdown itself is not specified yet, so the list stays empty for MBS.
- **Equities are out.** `EquityInput` has no `CostBasisInput`, so the flag cannot be set.

### Why lots are keyed by index, not by a new TaxLotProto id

- **`TaxLotProto` has no identity, and should not get one here.** It is a value type: open date, open quantity and price. An id would bring an identity model with it: who assigns it, whether it survives a partial close or a lot split, and whether ledger-service must persist it. That is a domain decision for ledger-service's tax-lot store, not something a valuation flag should force.
- **The index is already unique where it is used.** Within one request, position in `CostBasisInput.lots` names a lot unambiguously, and the response echoes the request in `valuation_request = 20`. Consumers join entries to lots through that echo.
- **valuation-service stays stateless.** It never needs to know or remember lot ids; it reports back positions in the list it was given.
- **Purely additive.** No field on `TaxLotProto`, so every stored lot and every existing request reads exactly as before, and rule `lm364` stays unchanged.

The cost: an index is only meaningful against the request that produced it. A consumer that reorders or filters its lots after the call must join against the echoed `valuation_request`, not its own copy.

## Rejected

- **A new `TaxLotProto` id.** See above: it adds an identity model and persistence concerns to a value type, for one consumer.
- **A shared domain message under `models/position`.** `lot_index` only makes sense inside one request; as a domain type it invites reuse where the index means nothing, and nudges services toward persisting a derived valuation figure.
- **A four-language reconciliation helper.** No consumer needs it yet, and four decimal implementations each carry their own rounding risk. The identity is stated in the proto comment instead.

## Consequences

- Old bytes parse with the flag `false` and `lot_cost_basis` empty. No migration.
- valuation-service owns filling the list, and an end-to-end test that the entries reconcile to `ADJUSTED_COST_BASIS`.
- Rollback after a release: mark the fields deprecated, then reserve 3 and 80; never reuse the numbers.
