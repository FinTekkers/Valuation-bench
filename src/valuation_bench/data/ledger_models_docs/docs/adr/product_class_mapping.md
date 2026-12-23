# Product class by product type (LM-634)

## Context

`FieldProto.PRODUCT_CLASS` is the security's product class. Java returns the
simple name of the model class that `Security.fromProto` builds, e.g.
`BondSecurity` or `EquitySecurity`. JS `getProductClass()` and Python
`get_product_class()` threw "Not implemented", and Rust had no getter, so no
service outside Java could label a security's class. The catalog's
`PRODUCT_CLASS` entry also gave `Bond` and `CashEquity` as examples, which no
code returns.

## Decision

The `PRODUCT_CLASS` entry in `ledger-models-protos/catalog/fields.json` holds
one flat map, `product_class_by_product_type`: one row per
`ProductTypeProto` leaf (every value except `PRODUCT_TYPE_UNKNOWN`), each
holding Java's class name. Its `examples` are `BondSecurity`,
`EquitySecurity` and `CashSecurity`.

This is the first `fields.json` entry that carries data beyond its metadata,
and the first code to read `fields.json`. `compile.sh` already copies it to
all four languages, and each package already ships it.

| | Rust | Python | JS/TS | Java |
| --- | --- | --- | --- | --- |
| Getter | `SecurityWrapper::product_class()` | `Security.get_product_class()` | `Security.getProductClass()` | `getField(PRODUCT_CLASS)` (unchanged) |
| Lookup | `wrappers::models::product_class::product_class_for` | `fintekkers.wrappers.models.security.product_class.product_class_for` | `productClassFor` (package index) | none |
| Unmapped | `ProductClassError::Unmapped { product_type }` | `UnmappedProductClassError(ValueError)` | `UnmappedProductClassError` | n/a |

- **Flat, keyed by leaf.** Each leaf has an explicit row. A missing row is a
  plain missing key, with no parent-chain inheritance, so a new leaf never
  picks up a label silently. The cost is about 30 rows.
- **Java is checked against the map, not driven by it.** Java's output is the
  source of truth and must not change. `ProductClassTest` asserts every leaf
  has a row and every row equals `Security.fromProto(...)`'s class name, so a
  new leaf or a renamed class fails CI. `ProductClassBaselineTest` compares
  Java against a baseline recorded at release v1.1.123.
- **Explicit `Security` rows.** `FX_SPOT`, `MONEY_MARKET_FUND`,
  `CRYPTOCURRENCY`, `STABLECOIN`, `GOLD` and `SILVER` map to `Security`
  because that is what Java builds for them today. They are rows, not a
  fallback.
- **No default label.** A type with no row, including `PRODUCT_TYPE_UNKNOWN`
  and an out-of-range number, raises the typed error naming the type (its
  name, or the number). JS looks up through a `Map`, so `__proto__` or
  `toString` never resolve. Python's error subclasses `ValueError`, which is
  what `get_product_class()` raised before.

## Known difference

For `PRODUCT_TYPE_UNKNOWN`, Java infers the type from the proto's shape
(`SecurityRules.inferProductType`: bond details become `TREASURY_NOTE`, cash
details `CURRENCY`, and so on). JS, Python and Rust do not, and raise the
typed error. Porting the inference is a later item.

## Tests

The shared golden cases are in
`ledger-models-protos/fixtures/product_class_golden_cases.json` (bond, TIPS,
FRN, MBS, equity, ETF, cash, index), read by `ProductClassTest.java`,
`product_class.test.ts`, `test_product_class.py` and `product_class_test.rs`.
`test_product_class.py` also checks the five `fields.json` copies are
byte-equal and that every example is a map value.
