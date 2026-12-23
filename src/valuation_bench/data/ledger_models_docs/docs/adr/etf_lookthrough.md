# ADR: ETF look-through for position queries

## Status

Accepted (LM-587; Plan LM-534). Additive only:

- `IndexConstituentProto.shares_held = 4` (`DecimalValueProto`) in `index_composition.proto`. `IndexCompositionProto.index_security = 10` now also accepts an `ETF` owner; its type and tag are unchanged.
- `QueryPositionRequestProto.lookthrough = 34` (`bool`) in `query_position_request.proto`.
- New message `PositionLookthroughProto` in `position.proto`: `SecurityProto via_security = 1`, `LookthroughLineKindProto line_kind = 2`.
- New enum `LookthroughLineKindProto`: `UNKNOWN_LINE_KIND = 0`, `DIRECT = 1`, `DERIVED = 2`, `CASH_AND_OTHER = 3`, `PREMIUM_DISCOUNT = 4`.
- `PositionProto.lookthrough = 24` (`PositionLookthroughProto`). The filed contract named tag 23, but LM-585 merged first and took 23 for `PositionProto.price_used`, so look-through takes the next free tag.

No field is renumbered, renamed, retyped or removed. `scripts/checks/wire-diff.py` rule `lm587` allows exactly these additions (`test-fixtures/field-changes/lm-587.json`).

LM-647 amends comments only: the `shares_held` unit for constituents priced per 100 face (see Units). No field, enum or RPC changes.

## Context

A position query shows an ETF such as SPY as one row. A user cannot see what they hold through the fund: AAPL held via SPY is invisible next to AAPL held directly.

This item changes only the contract. ledger-service builds the lines in a later item, and that item carries the end-to-end test (query SPY with the flag on, check the lines and their sum, check the flag-off response is unchanged).

## Decision

The proto comments are the spec, chiefly the one on `QueryPositionRequestProto.lookthrough`. In short:

```proto
message IndexConstituentProto {
  ...
  fintekkers.models.util.DecimalValueProto shares_held = 4;
}

message QueryPositionRequestProto {
  ...
  bool lookthrough = 34;
}

message PositionProto {
  ...
  PositionLookthroughProto lookthrough = 24;
}

message PositionLookthroughProto {
  fintekkers.models.security.SecurityProto via_security = 1;
  LookthroughLineKindProto line_kind = 2;
}
```

- **Off by default.** With `lookthrough` unset, nothing new is written: requests and responses serialize byte-identical to before, in Java, Python, Rust and JS.
- **Method**, for an ETF row with quantity `ETF qty` on position date D:
  - Holdings: the latest `IndexCompositionProto` for the ETF with `effective_date <= D`.
  - Derived qty = ETF qty × `shares_held` ÷ `SHARES_OUTSTANDING`, at 12 decimal places, half-even.
  - `SHARES_OUTSTANDING` is the ETF's latest observation on or before the composition's `effective_date`. It is read at the composition's `effective_date`, not the position date: `shares_held` and shares outstanding must describe the same fund on the same day, or the derived quantities do not add up to the fund.
  - Derived MV = derived qty × constituent price.
  - ETF MV = ETF qty × price.
  - Premium/discount = ETF qty × (price − NAV). Negative at a discount.
  - Cash & other = ETF qty × NAV − Σ derived MV.
- **NAV fallback.** NAV is the latest `NAV_PER_SHARE` on or before D. When it is older than D, the lines use it and the warning `NAV for SPY on <nav date> used for <position date>` is added.
- **No P&L or cost basis on look-through lines.** Derived lines never carry P&L or cost basis, because they belong to the ETF lot: the fund bought the constituents, the holder bought the ETF. On every `DERIVED`, `CASH_AND_OTHER` and `PREMIUM_DISCOUNT` line, requested P&L and cost-basis measures, and any measure but `DIRECTED_QUANTITY` and `MARKET_VALUE`, are absent, not zero. Zero would claim a known value.

### Fund composition

A fund's holdings reuse `IndexCompositionProto`, with an `ETF` owner in `index_security` and `shares_held` on each constituent. No new message is added.

- The temporal model (`effective_date <= D`, bitemporal `valid_from`/`valid_to`, `is_link`) is exactly what holdings need. `IndexCompositionService` already stores and serves it.
- `weight` and `shares_in_index` describe an index, not a fund's share count. `shares_held` is set for ETF owners only and left unset for index owners, so existing index compositions read as before.
- A separate `FundHoldingsProto` would copy every field but one and need its own service.

### Units

Amended by LM-647 (Plan MDI-221). One unit rule for `shares_held`:

- For a constituent priced per 100 face (`PriceTypeProto.PERCENTAGE`, e.g. a TBILL), `shares_held` = face held ÷ 100.
- Derived qty uses the same unit, so derived qty × price is market value, with no extra divisor. Face 1,000,000 at 99.5 gives `shares_held` 10,000 and market value 995,000.
- Equity `shares_held` is unchanged: it is the shares the fund held.
- This derived qty is not the bond position-quantity unit (face) that `MARKET_VALUE` in `measure.proto` uses. Multiply by 100 before merging derived lines with direct ones or valuing them with `MARKET_VALUE`.

The golden case `BIL TBILL per 100 face` in `ledger-models-protos/fixtures/etf_lookthrough_golden_cases.json` proves the rule in Java, Python, Rust and JS; `SPY equity shares_held unchanged` proves equity is unchanged.

### Line identity

With the flag on, the server returns flat `PositionProto` rows in the same `positions` list. Each row carries `lookthrough`, identified by (`via_security`, `line_kind`).

| `line_kind` | `via_security` | `SECURITY` field | `DIRECTED_QUANTITY` | `MARKET_VALUE` |
| --- | --- | --- | --- | --- |
| `DIRECT` | unset | as without look-through | as without look-through | as without look-through |
| `DERIVED` | the ETF | the constituent | derived qty | derived MV |
| `CASH_AND_OTHER` | the ETF | unset | unset | Cash & other |
| `PREMIUM_DISCOUNT` | the ETF | unset | unset | premium/discount |

- **The ETF row is replaced.** A client that needs the ETF total groups the rows by `via_security` and sums `MARKET_VALUE`.
- Fields that describe the security (`SECURITY`, `PRODUCT_TYPE`, …) describe the constituent on `DERIVED` lines and are unset on the two reconciling lines. Other requested fields (`PORTFOLIO`, …) are copied from the ETF row.
- **One set per ETF row returned.** With `position_type = TAX_LOT`, each ETF lot gets its own lines.
- **Never merged.** A constituent held directly and through the ETF stays on separate rows: one `DIRECT`, one `DERIVED`.
- **Every other row is `DIRECT`.** A client can then tell "no look-through asked for" (tag unset) from "held directly" (`DIRECT`).
- `UNKNOWN_LINE_KIND = 0` follows the repo's zero-value convention and is never written.

### Rounding

- Derived MV, ETF MV and premium/discount are each rounded to the cent, half-even.
- Cash & other is the residual: `ETF qty × NAV` is taken as ETF MV − premium/discount after both are rounded. So Σ derived MV + Cash & other + premium/discount = ETF MV exactly, to the cent.
- Cash & other is within one cent of the unrounded formula, and may be negative when the listed holdings are worth more than the fund's NAV (for example, the composition is older than the NAV).

### Missing inputs and warnings

When an input is missing, the ETF row is kept as one `DIRECT` row and a warning is added:

| Missing | Warning |
| --- | --- |
| composition on or before D | `no holdings for SPY on or before <date>` |
| `SHARES_OUTSTANDING` on or before `effective_date` | `no SHARES_OUTSTANDING for SPY on or before <effective date>` |
| `NAV_PER_SHARE` on or before D | `no NAV for SPY on or before <date>` |
| ETF price on D | `no price for SPY on <date>` |
| (NAV older than D: lines still produced) | `NAV for SPY on <nav date> used for <position date>` |

- Warnings go in `QueryPositionResponseProto.errors_or_warnings.warnings`, code `WARNING`, text in `detail.message_for_user`.
- `SPY` stands for the ETF's `EXCH_TICKER` identifier value (its first, when several). Dates are ISO `yyyy-MM-dd`.

### Paging

Position queries are not paged today: `QueryPositionRequestProto` has no limit or page token. Any future paging must keep one ETF's lines on one page.

### EXCLUDED lines (LM-676)

Additive (`wire-diff.py`, rule `lm676`): `LookthroughLineKindProto.EXCLUDED = 5`,
`PositionLookthroughProto.excluded_reason = 3` and

```proto
enum LookthroughExclusionReasonProto {
  UNKNOWN_EXCLUSION_REASON = 0;
  UNRESOLVED_HOLDING = 1;      // no security matched the holding by ticker
  UNSUPPORTED_INSTRUMENT = 2;  // e.g. an equity-linked note, a swap, a future
}
```

Some funds hold things look-through cannot derive. JEPI holds equity-linked
notes beside its stocks. Folding them into Cash & other would hide them.

- **One `EXCLUDED` line per `via_security` and `excluded_reason`**, with the
  same identity as the reconciling lines: `SECURITY` field and
  `DIRECTED_QUANTITY` unset, P&L and cost basis absent, not zero.
- **Its own total.** `MARKET_VALUE` on the line is the excluded holdings'
  value attributed to the ETF row. Clients sum excluded value apart from
  Cash & other.
- **`excluded_reason`** is set only on `EXCLUDED` lines. Every other line, and
  every row from before LM-676, reads it as unset.
- **Cash & other changes meaning.** With `EXCLUDED` lines, Cash & other =
  ETF qty × NAV − Σ derived MV − Σ excluded MV. Excluded value is never
  folded into it. With no `EXCLUDED` line it is as before, so outputs from
  before LM-676 are unchanged.
- **Clients must include `EXCLUDED` lines to reconcile.**
  Σ derived MV + Cash & other + Σ excluded MV + premium/discount = ETF MV.
  A client older than this release sees `5` as an unknown line kind; if it
  sums only the kinds it knows, it undercounts the ETF by the excluded value.
  So **LS-314 must not emit `EXCLUDED` lines until every client has raised
  its minimum ledger-models version to this release.**

| `line_kind` | `via_security` | `SECURITY` field | `DIRECTED_QUANTITY` | `MARKET_VALUE` |
| --- | --- | --- | --- | --- |
| `EXCLUDED` | the ETF | unset | unset | the excluded holdings' value |

#### Stored excluded holdings (LM-676, ruling 23 Dec)

The composition carries the holdings behind those lines (found by MDI-272):
`IndexCompositionProto.excluded_holdings = 22`, a repeated

```proto
message IndexExcludedHoldingProto {
  LookthroughExclusionReasonProto reason = 1;
  string description = 2;                          // as the fund reports it; never a CUSIP
  fintekkers.models.util.DecimalValueProto market_value = 3;
}
```

- **`market_value`** is the whole fund's value of the holding in USD on the
  composition's `effective_date`: not per share and not per ETF row.
- **An ETF row's share** = `market_value` × ETF qty ÷ `SHARES_OUTSTANDING`,
  with `SHARES_OUTSTANDING` read at `effective_date`, as for `shares_held`.
  It needs no price, and it never goes into Cash & other. It is summed by
  `reason` into the row's `EXCLUDED` lines.
- **Empty** on index compositions and on compositions from before LM-676;
  such a composition decodes as an empty list.

## Rejected

- **B: lines nested under the ETF row.** The ETF row would stay with its lines inside its tag-24 message. The message becomes recursive, a naive sum counts the ETF twice, and a page could split one ETF's children.
- **C: a shared four-language look-through calculator.** It would keep services from drifting on rounding and the warnings, but doubles the work across four decimal implementations, for one consumer (ledger-service). The proto comment and `ledger-models-protos/fixtures/etf_lookthrough_golden_cases.json` are the spec instead. Revisit C when a second consumer needs the maths.

## Consequences

- Old bytes parse with `lookthrough` false and tag 24 unset. No migration.
- ledger-service owns computing the lines, the warnings and the end-to-end test.
- The golden cases check the formulas in Java, Python, Rust and JS with decimal types. They do not test a service.
- Rollback after a release: mark the fields deprecated, then reserve 4, 34 and 24; never reuse the numbers.
