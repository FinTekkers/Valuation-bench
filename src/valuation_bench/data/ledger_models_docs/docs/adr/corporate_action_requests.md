# ADR: Corporate-action requests and the two `Security` RPCs

## Status

Accepted (LM-591, filed by Plan LM-558). Protos, comments, type registration
and round-trip tests only. The security service implements the RPCs in a
later item, which owns their end-to-end tests.

## Context

`DividendProto` (`dividend.md`) and `SplitProto` (`split.md`) need a way in
and a way out. The `Security` service already owns security reference data,
and corporate actions are reference data about a security.

## Decision

Two RPCs on `Security` (`security_service.proto`):

```
rpc CreateOrUpdateCorporateActions (CreateCorporateActionsRequestProto)
    returns (CreateCorporateActionsResponseProto);
rpc SearchCorporateActions (QueryCorporateActionsRequestProto)
    returns (QueryCorporateActionsResponseProto);
```

and four messages in `fintekkers/requests/security/`:

| Message | Fields |
| --- | --- |
| `CreateCorporateActionsRequestProto` | `operation_type = 10`, `repeated DividendProto dividends = 20`, `repeated SplitProto splits = 21`, `as_of = 22` |
| `CreateCorporateActionsResponseProto` | `corporate_actions_request = 20` (echo), `dividends = 30`, `splits = 31` (as stored), `SummaryProto errors_or_warnings = 40` |
| `QueryCorporateActionsRequestProto` | `repeated UUIDProto security_ids = 20`, `ex_date_from = 21`, `ex_date_to = 22`, `as_of = 23`, `limit = 50`, `page_token = 51` |
| `QueryCorporateActionsResponseProto` | `query_request = 20` (echo), `dividends = 30`, `splits = 31`, `next_page_token = 50` |

Each carries `object_type = 1` and `version = 2` (`ObjectTypeProto` 140 to
143). The response message for create is not named in the item's outcome; an
RPC must return something, and it mirrors `CreateSecurityResponseProto`.

### Two knowledge times on a create request

The request and each record both carry `as_of`. **A record's own `as_of`
wins.** A record whose `as_of` is unset takes the request's. Both unset: the
server's receive time. The stored record always has its `as_of` set, and the
response returns it.

### Errors

- Create: a missing `security_id`, `ex_date`, `amount`, `from_quantity` or
  `to_quantity` on any record, both lists empty, or an unknown `security_id`
  is a field-level error in `errors_or_warnings` naming the record and
  field. Nothing from the request is stored.
- Search: `ex_date_from` after `ex_date_to`, or a bad or expired
  `page_token`, is an invalid argument. An unknown `security_id` is not an
  error: it matches nothing, so the lists are empty.
- The gRPC status mapping is up to the service.

### Why `SearchCorporateActions` is unary and paged

`Security.Search` is server-streaming because a security search can return
the whole universe. Corporate actions are few per security per year, and a
caller (lot restatement, a price series run) wants them as one ordered list
for a date range. A unary call with the paging fields of
`docs/adr/query_paging.md` (`limit`, `page_token`, `next_page_token`, same
names, types and numbers 50 and 51) keeps that simple and still bounds a
large request. `limit` counts dividends and splits together. Fewer items
does not mean last page; only an empty `next_page_token` does.

### Why two lists and no envelope

Typed lists cannot carry the wrong payload, and there is no `oneof` to keep
in step across four languages. Adding return of capital or spin-offs later is
one more repeated field on each message: additive.

## Consequences

- Additive only: new messages and RPCs; every existing field, value and RPC
  is unchanged (`wire-diff.py`, rule `lm591`; `test_query_paging_contract.py`
  pins the RPC list).
- Round-trip tests in every language read
  `ledger-models-protos/fixtures/corporate_action_golden_cases.json`.
