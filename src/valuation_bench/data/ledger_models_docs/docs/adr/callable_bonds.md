# ADR: Callable bonds keep their maturity; the call date is a separate field

## Status

Accepted (LM-465). Superseded in part by LM-550: see the last section.

## Context

Older 30-year Treasuries (issued 1979-84) were callable. SOMA held 11 of them from 2004, for example `912810CK2`, the 10⅜% "Bonds of 2004-2009": legal maturity **2009-11-15**, first call date **2004-11-15**. Treasury called all 11. The NY Fed feed reports each one's call date as its maturity; FiscalData's auction records carry `callable: Yes` and `call_date`. No proto had a field for either.

The owner's ruling: the security keeps its **original maturity**, and an exercised call shows up as transactions (a SELL to zero on the call date). The loader needs the call date on the security to book that.

## Decision

### Two flat fields on `BondDetailsProto`

```proto
bool callable = 9;
fintekkers.models.util.LocalDateProto call_date = 10;
```

- `callable` is true when the issuer may redeem the bond before `maturity_date`. Default false.
- `call_date` is the **first** date the issuer may redeem the bond at par. It is not the maturity date and never changes `maturity_date`, which stays the legal final maturity. It is set only when `callable` is true and unset otherwise, with no placeholder date (LM-441).
- Purely additive: 9 and 10 were the next free numbers. Nothing is renumbered. `scripts/checks/wire-diff.py` rule `lm465` allows exactly these two additions (`test-fixtures/field-changes/lm-465.json`).
- Existing serialized bonds read back as `callable = false` with `call_date` unset. No migration.

### Wrappers: store and expose only

| Binding | Callable | Call date (unset → null) | Setters |
|---|---|---|---|
| Java | `BondSecurity.isCallable()` | `BondSecurity.getCallDate()` → `LocalDate` or `null` | `setCallable(boolean)`, `setCallDate(LocalDate)` (`null` clears) |
| Python | `Security.is_callable()` | `Security.get_call_date()` → `date` or `None` | none |
| JS/TS | `Security.isCallable()` | `Security.getCallDate()` → `Date` or `null` | none |
| Rust | `SecurityWrapper::callable()` | `SecurityWrapper::call_date()` → `Option<NaiveDate>` | none |

- Java puts the accessors on `BondSecurity`, where its maturity accessors live; `TIPSBond`, `FloatingRateNote` and `MortgageBackedSecurity` inherit them. Python, JS and Rust put them on the base security wrapper, next to the maturity getters, and return false / null for a security with no bond details.
- Only Java gets setters, because Java builds securities through the wrapper. Python, JS and Rust callers set the proto fields directly. That matches the item: a getter in every language.
- The getters are **pass-through**. A stored `call_date` is returned even when `callable` is false, and Java `setCallable(false)` does not clear `call_date`. Hiding or reconciling the two would be validation logic, which this item rules out.
- Rust's `call_date()` returns `None` for an invalid stored date (for example month 13), the same as `maturity_date()`.
- `maturity_date`, every maturity getter and `getField(MATURITY_DATE)` are unchanged: they return the legal maturity, never `call_date`.

## Options rejected

- **Nested `CallProvisionProto`** (with `callable` derived from presence). It would rule out an inconsistent bool and date and leave room for a call schedule, but the item names `bool callable` and `call_date`, and a call schedule is out of scope.
- **`FieldProto` entries plus a consistency validator** (`call_date` set without `callable`, or not before `maturity_date`). Useful later, but it adds a contract change to position and filter code in every service, and this item is store and expose only. It can be its own item once the loader needs it.

## Consequences

- `callable` and `call_date` can disagree (false with a date). Nothing enforces the rule in the proto comment yet; a validator is a possible follow-up. LM-552 added call-term rules ([call_schedule_validation.md](call_schedule_validation.md)); a callable bond with only `call_date` stays valid.
- No call price, notice period or list of call dates. A bond with a call schedule beyond the first call date carries only that first date.
- No valuation, cash-flow, yield or validation code reads either field.
- The SOMA loader books an exercised call as a SELL to zero on `call_date`; that is a separate consumer item after this releases.

## Superseded in part by LM-550

Status: Accepted (LM-550, Plan LM-520). Real corporate bonds carry call schedules: step-down prices, call windows, par calls and make-whole calls. Yield to call and yield to worst (VS-199, MDI-189) need the whole schedule, not one date.

### What this supersedes

- Under **Options rejected**, "a call schedule is out of scope" no longer holds: `BondDetailsProto` now carries one.
- Under **Consequences**, "No call price, notice period or list of call dates" no longer holds for call prices and dates. Notice periods are still not modelled.
- The **Wrappers** table above: the schedule getters and setters below exist in all four languages.

Everything else above still stands: `maturity_date` stays the legal final maturity, `callable` and the old getters are unchanged, and an exercised call is still booked as transactions.

### Decision

```proto
// bond/call_schedule.proto
enum CallTypeProto { UNKNOWN_CALL_TYPE = 0; ONE_TIME = 1; FROM_DATE = 2; PAR_CALL = 3; MAKE_WHOLE = 4; }
message CallScheduleEntryProto {
  LocalDateProto start_date = 1;
  DecimalValueProto price = 2;                           // clean, per 100 face
  CallTypeProto type = 3;
  optional DecimalValueProto make_whole_spread_bps = 4;  // MAKE_WHOLE only
}
// BondDetailsProto
LocalDateProto call_date = 10 [deprecated = true];
repeated bond.CallScheduleEntryProto call_schedule = 12;
```

- Purely additive. `call_date` keeps number 10 and its type; it is deprecated, never deleted or reused. `scripts/checks/wire-diff.py` rule `lm520` allows exactly these additions (`test-fixtures/field-changes/lm-520.json`; named for the Plan item, implemented by LM-550).
- **`call_date` now means the first `PAR_CALL` date.** Bonds stored before LM-550 keep the old meaning, the first date callable at par. Nothing derives `call_date` from `call_schedule`, or the reverse; readers must not assume the two agree.
- Stored bonds read back unchanged: a bond with only `call_date` keeps it, with an empty schedule.

### The street convention (the proto comments are the spec)

The comments on `CallTypeProto` and `CallScheduleEntryProto` are the spec. VS-199 and MDI-189 must match them:

- A call is priced as a bullet at the call price: the bond redeems at `price` on the call date, with no coupons after it.
- `ONE_TIME` is callable on `start_date` only. A `ONE_TIME` entry whose `start_date` is on or before settlement is ignored (LM-556).
- `FROM_DATE` and `PAR_CALL` are callable from `start_date` up to the next entry's `start_date`, or to `maturity_date` for the last entry. A window whose end is on or before settlement is ignored.
- **Call exercisable at settlement (LM-556, replaces LM-550's settlement-date rule):** a `FROM_DATE` or `PAR_CALL` window whose `start_date` is on or before settlement uses the notice date, settlement + 30 calendar days, unadjusted, at that entry's price. The window is ignored if the notice date is not before its end. A window opening after settlement uses its `start_date`. The 30 days is a fixed convention; bond-specific notice periods are not modelled. See [call_at_settlement.md](call_at_settlement.md).
- `PAR_CALL` has `price` = 100 by convention; wrappers do not enforce it.
- `MAKE_WHOLE` is excluded from worst. Its `price` is the floor, usually 100: the call price is max(price, make-whole PV). The PV discounts the remaining flows at the reference Treasury + `make_whole_spread_bps` (50 = T+50 bps), up to the first `PAR_CALL` date, or to maturity if there is none.
- Writers list entries in ascending `start_date` order. Wrappers do not sort or validate; the security validators check the call terms (LM-552, [call_schedule_validation.md](call_schedule_validation.md)).

### Wrappers: store and expose only

| Binding | Entry type | Getter (unset → empty) | Setter (replaces the list; empty clears) | On an unhydrated link |
|---|---|---|---|---|
| Java | `common.models.security.bonds.CallScheduleEntry` | `BondSecurity.getCallSchedule()` → unmodifiable `List` | `BondSecurity.setCallSchedule(List)` (`null` clears) | writes through the overlay, like every Java setter |
| Python | `wrappers.models.security.call_schedule.CallScheduleEntry` (frozen dataclass) | `Security.get_call_schedule()` → `list` | `Security.set_call_schedule(iterable)` | `ModelValidationError` naming `bond_details.call_schedule` |
| JS/TS | `CallScheduleEntry` (`node/wrappers/models/security/call_schedule.ts`) | `Security.getCallSchedule()` → array | `Security.setCallSchedule(entries)` | `ModelValidationError` naming `bond_details.call_schedule` |
| Rust | `wrappers::models::call_schedule::CallScheduleEntry` | `SecurityWrapper::call_schedule()` → `Vec` | `SecurityWrapper::set_call_schedule(&[..])` → `Result` | `Error::Validation` naming `bond_details.call_schedule` |

- Each entry type holds native values (dates, exact decimals, the `CallTypeProto` value) and converts through that language's serializers. An unset `start_date`, `price` or spread reads back as null / `None`, never zero.
- **`set_call_schedule` is the first setter on the Python, JS and Rust security wrappers**, which were read-only before. It is there on purpose: loaders in every language need to write a schedule. Python and JS raise on an unhydrated link because hydration replaces the proto and the write would be lost silently (JS cannot hydrate inside a sync setter). Rust raises on any link, because its accessors read the resolved proto. Java is the one exception: it writes through its overlay.
- **No `call_date` setters were added** to Python, JS or Rust: the field is deprecated. "Setters in all four languages" means the schedule setters.
- Java's `getCallDate()` / `setCallDate()` are now `@Deprecated` but still pass-through. Rust library code that reads the field uses `#[allow(deprecated)]`, since `test.sh` builds the library with `-D deprecated`.

### Consequences

- Downstream Rust crates that build `BondDetailsProto` with a struct literal and no `..Default::default()` must add `call_schedule`; crates with `#![deny(warnings)]` fail on any use of `call_date`. Java callers of `BondSecurity.getCallDate()` (the SOMA loader in ledger-service) get deprecation warnings. The release notes list all three.
- No valuation, yield or validation code reads the schedule here: yield to call and yield to worst are VS-199. Yield to maturity and durations do not change.
- No cross-language wire fixture: each language proves its own round trip.
