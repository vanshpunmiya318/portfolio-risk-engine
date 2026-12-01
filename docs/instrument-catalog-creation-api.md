# Protected instrument creation API

Registration is global to the selected managed V3 catalog, including an empty
database with no portfolios. Registration does not create a holding, trade,
cash movement, price, provider mapping, or corporate-action coverage. A new
instrument is manual and user-supplied. Its provider is unassigned and its
listing reference is stored as supplied evidence. The service performs no
provider verification, network fetch, or market-data synchronization.

## Transport and binding

| Method and path | Required request data |
| --- | --- |
| `GET /api/instruments/creation/availability` | Existing protected local session. The database context header is optional. Legacy read-only mode can only report unavailability. |
| `POST /api/instruments` | Existing protected local session, exact browser `Origin`, `X-RiskEngine-Request: 1`, and JSON body |
| `GET /api/instruments/operations/{operation_id}` | Existing protected local session and exactly one each of `X-RiskEngine-Database-Context`, `X-RiskEngine-Database-Id`, and `X-RiskEngine-Write-Epoch` |

These routes accept no query parameters. They use the existing loopback Host,
Origin, cookie, and forwarded-header policy. Safe GETs do not require the POST
proof header. Responses use `Cache-Control: no-store`. Successful responses
carry the checked `X-RiskEngine-Database-Context` when available. The submit
callback rechecks the protected session and current physical context inside
the managed writer reservation. Logical identity and epoch are checked by
the catalog executor before it reads a receipt or attempts creation.

Availability returns HTTP 200 with
`{available, reason, context, schema_version, schema_eligible, binding, guidance}`.
The boolean `schema_eligible` means the file declares V3. Availability also
requires a validated image and eligible write target. A normal available
response has null reason and guidance. The `binding` is
`{context, database_id, write_epoch}` when available and null otherwise.
Context or schema can be null if the file cannot be identified. An eligible
V2 target reports `upgrade_required` with guidance for explicit offline
migration. Unavailability can also report `read_only`, `ineligible_target`,
`unsupported_schema`, `maintenance_required`, `recovery_required`,
`lock_contention`, `stale_context` or `storage_unavailable`.
Availability is advisory and never upgrades a database.

The POST body contains `venue_mic`, `display_symbol`, `name`, `asset_type`,
`currency`, `listing_reference`, optional `sector`, `operation_id`,
`database_id`, `write_epoch` and `context`. Its size limit is **32 KiB** of
UTF-8 JSON bytes, including escaped JSON. Set `Content-Type: application/json`
with optional UTF-8 charset. The body must be a JSON object with unique keys
and exact field types. The command enforces the [C1 field rules](instrument-catalog-commands.md#reviewed-fields),
including 32 ASCII symbol characters and Unicode bounds of 256 for name, 128
for sector, and 2048 for reference. Omitted and null sector are equivalent.
The request layer preserves the exact reviewed text and the C1 fingerprint.
Context is 64 lowercase hexadecimal characters. Logical identity, epoch, and
operation ID are 32 lowercase hexadecimal characters each, encoding nonzero
16-byte values. Logical identity and epoch must differ.

## Results and reconciliation

| HTTP 200 result | Fields |
| --- | --- |
| Commit or matching explicit replay | `{"status":"committed","operation_id":"…","instrument_id":"…"}` |
| Exact existing instrument under a new operation | `{"status":"already_exists_exact","operation_id":"…","instrument_id":"…"}` |
| Status with no receipt in the valid current scope | `{"status":"absent","operation_id":"…"}` |

IDs are exact decimal strings. A first commit and matching replay intentionally
share the same representation. `already_exists_exact` creates no receipt.
An absent status describes the queried snapshot. It does not establish the
outcome in a different history or epoch. Status uses only the catalog receipt
table and never executes a command. Financial operations are reconciled
through their existing separate endpoint and domain.

Errors use `{reason, attempt_outcome, operation_status: "unresolved"}`.
`attempt_outcome` is `not_started`, `rolled_back`, `committed`, `unknown`,
or null for an availability error. These values describe this attempt. A
later rolled-back or denied attempt does not resolve earlier uncertainty.
A committed attempt error without the original effect ID still needs status
reconciliation. Conflict and ambiguity errors omit existing instrument IDs
and all errors omit submitted text, database paths and raw SQLite errors.

| HTTP | Reasons |
| --- | --- |
| 400 | `request_denied` for invalid Host, or `invalid_command` on interrupted body read |
| 401 | `session_required` |
| 403 | `request_denied`, `read_only`, `ineligible_target` |
| 409 | `stale_context`, `stale_database_id`, `stale_write_epoch`, `unsupported_schema`, `operation_conflict`, `listing_conflict`, `inherited_identity_ambiguous`, `instrument_id_exhausted` |
| 413 | `body_too_large` |
| 415 | `unsupported_media_type` |
| 422 | `invalid_command`, `invalid_binding` |
| 503 | `maintenance_required`, `lock_contention`, `recovery_required`, `allocation_failed`, `storage_unavailable` |

`stale_context` sets `X-RiskEngine-Context-Changed: 1`. Session renewal after
restart requires fresh availability and transport context. Keep the original
logical identity, epoch, operation ID and reviewed command. A different
database ID or epoch fences that evidence. Restore rotates the epoch and
adoption also changes identity. A changed transport context alone does not
fence a receipt in the same logical history.

Normal application startup establishes the location ownership file before
requests. A fault-injected cold start that bypassed that step reproduced the
existing first-time ownership creation race through the production router.
One HTTP attempt failed with a controlled storage error before starting and
one committed a single effect. The shared lifecycle behavior is unchanged.

## Refresh and client pending evidence

V3 search and detail return `X-RiskEngine-Catalog-Revision` from the same
read snapshot as the data. Its opaque token binds context and the append-only
catalog receipt count. A new committed create changes the revision. Replay,
exact-existing, and unsuccessful attempts do not. Restore and replacement
change context. Earlier-schema reads omit the header.

Cursors remain context-bound and seek by increasing ID. They can continue
after a new insert, which may appear later in a subsequent snapshot. C3 should
discard cached pages and restart from page one after a committed creation or
when a page reports a different revision than the first page. A revision
does not detect arbitrary external catalog edits or future provider changes.
Cash and report revision contracts are separate.

C3 retains one exact pending catalog command and its original logical
binding independently of pending cash evidence. On reload or session renewal,
use scoped lookup first. Offer exact replay only after explicit confirmation
in the same valid logical scope. An exact-existing result cannot acknowledge
the original pending operation. See the [Instruments workspace](instrument-workspace.md)
for the implemented browser workflow.
