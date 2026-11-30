# Cash-flow API and Phase 2.7C integration

The production API records append-only deposits and withdrawals with the existing
managed V2/V3 durable receipt executor. In React, open Transactions and choose
**Record cash movement**. The flow is append-only. Trade entry, editing,
reversals, corrections and imports are outside the current workflow.
All routes use the existing application access policy and return
`Cache-Control: no-store`. In protected mode, use the current local-session
cookie. POST also requires the exact local browser Origin and
`X-RiskEngine-Request: 1`. The legacy-read-only API mode permits reads only.

## Routes and payloads

Routes in this table are relative to `/api/portfolios/{portfolio_id}/cash-flows`.
Portfolio IDs are positive integers through 9007199254740991.

| Method and suffix | Response |
| --- | --- |
| GET `/availability` | `{available, reason, today, portfolio_id, currency, binding, guidance}`. `today` is the server UTC date. `binding` is `{context, database_id, write_epoch}` when available and otherwise null. `reason` and `guidance` are nullable. |
| POST with no suffix | Strict JSON `{kind, amount, date, operation_id, context, database_id, write_epoch}`. Success is HTTP 200 and returns the committed receipt below. Matching replay returns the same receipt. |
| GET `/operations/{operation_id}` | Requires `X-RiskEngine-Database-Context`, `X-RiskEngine-Database-Id`, and `X-RiskEngine-Write-Epoch`. HTTP 200 returns the committed receipt or `{status: "absent", operation_id, portfolio_id}`. |
| GET `/summary?as_of=YYYY-MM-DD` | `{status, reason, portfolio_id, currency, as_of, cash_balance, net_external_contributions, cash_revision}`. Status is `available` or `unavailable`. Amounts are JSON numbers for available results, including zero on a valid empty ledger, and null for an invalid ledger or currency conflict. |
| GET `/revision` | `{portfolio_id, cash_revision}`. Use equality to compare the opaque token. |

A committed receipt is `{status: "committed", operation_id, portfolio_id, kind, cash_flow_id}`.
`cash_flow_id` is a decimal string to preserve SQLite integer precision. `kind` is
`deposit` or `withdrawal`. A receipt acknowledges the recorded operation without
providing current balance or portfolio metadata.

Generate one nonzero 16-byte operation ID as 32 lowercase hexadecimal characters.
`database_id` and `write_epoch` are opaque 32-character lowercase hex values.
`context` is the current opaque 64-character lowercase hex transport token.
Use the binding returned by availability at the time the operation is confirmed.
The route portfolio and original database ID and epoch stay fixed thereafter.

Send the amount as exact plain decimal text, at most 64 characters, in the
inclusive range 0.000001 through 1000000000000 with at most 15 significant digits.
Digits are required before and after a decimal point when it is present. Leading
zeros and redundant trailing fractional zeros are accepted. The server uses
binary64 round-trip validation and rejects amounts swallowed by ledger arithmetic.
Require canonical Gregorian YYYY-MM-DD. New entries and summary cutoffs cannot
exceed the server UTC date. Matching committed replay precedes mutable date and
ledger checks. The server supplies portfolio currency and source.

Cash writes require writable managed V2 or validated V3 and USD or EUR. Availability returns
`upgrade_required` with offline guidance for eligible v1, `read_only` for a
read-only target, and `unsupported_cash_currency` for an inherited unsupported
currency on an otherwise writable target. A read can also fail with a typed
error below when the portfolio or database is unavailable. Availability is
advisory. A subsequent write rechecks authorization, scope and ledger validity.

The cash summary validates the recorded portfolio history in its read snapshot.
It uses the explicit inclusive cutoff to sum signed external flows and trade
costs and proceeds. It requires no prices. Invalid history, including defects
outside the selected cutoff, makes the summary unavailable. Supported V1, V2, V3
and legacy read-only targets retain this summary even when cash entry is disabled.

## Error and reconciliation contract

Controlled cash route errors are `{reason, attempt_outcome, operation_status: "unresolved"}`.
`attempt_outcome` is `not_started`, `rolled_back`, `committed`, `unknown`, or null
when the read has no submission attempt. It describes this HTTP attempt only.
Use the reason to explain the error and preserve the unresolved operation
whenever a prior attempt could have committed.

| HTTP | Reasons |
| --- | --- |
| 400, 401, 403 | `request_denied`, `session_required`, `read_only` |
| 404 | `portfolio_unavailable` |
| 409 | `operation_conflict`, `stale_context`, `upgrade_required` |
| 422 | `invalid_cash_input`, `future_cash_date`, `unsupported_cash_currency`, `currency_conflict`, `invalid_existing_ledger`, `insufficient_cash`, `nonfinite_cash`, `cash_amount_swallowed` |
| 503 | `recovery_required`, `storage_unavailable`, `lock_contention` |

A matching committed receipt can clear its pending entry. If this was the only
dispatch and no prior attempt is uncertain, a trustworthy typed `not_started`
or `rolled_back` result can clear that newly pending entry. An `absent` lookup
means no receipt was visible in that read snapshot. A competing writer may
still commit. Keep the exact original command on absence, unknown or lost
responses, a binding dispute, or failure of a replay when an earlier attempt
remains uncertain. A confirmed commit with a missing receipt body should be
reconciled through lookup. HTTP status alone does not establish safe replacement.

React persists a frozen record in `sessionStorage` before dispatch with
only operation ID, portfolio ID, movement kind, exact decimal amount, date,
original database ID, original write epoch, record version, and attempt uncertainty.
Recovered records are treated as potentially dispatched. One unresolved cash
record blocks additional cash submissions in that tab across all portfolios.
Portfolio management has its own storage key. The cash record contains no
credentials or unrelated history. If persistence fails, the app stops before dispatch. It offers replay
only after explicit confirmation of the exact stored command. Automatic
mutation retries, replacement IDs for unresolved commands, and rebinding to
another database or epoch are prohibited. Closing the tab, clearing storage or
browser storage policy can lose the evidence. Same-origin scripts can read the
record, so the frozen cash details have tab-scoped persistence and limited privacy.

After restart or session loss, restore the protected session and get fresh
availability. Substitute only the transport context after checking that both
logical tokens match the frozen command. Offline V2-to-V3 migration keeps both
tokens and preserves the original receipt and effect. Adoption, replacement with
another history, and restore fence the original command. The financial endpoint
only resolves financial receipts in the relevant portfolio and active epoch.
Operation IDs are opaque correlation identifiers
in the status URL, not credentials. Logical binding tokens travel in headers
for lookup to keep them out of URLs. The protected launcher disables API access
logs. The routes do not log submitted payloads or return raw database errors.

## Cash and report revisions

Cash revision binds physical and logical database identity and active epoch
on V2 and V3, with the current database context as the fallback for supported
legacy schemas. It also binds portfolio ID and its cash-flow row count. A new
cash movement changes that portfolio's revision. Replay, rollback and writes
to another portfolio leave it stable. Restore or database replacement changes
the binding. This token tracks append-only cash activity within the supported
model. It does not track arbitrary external edits, trade activity, catalog
metadata or market data. Reload report previews after migration or replacement.

For report preview, send `X-RiskEngine-Report-Revisions: 1`. The response supplies
`X-RiskEngine-Cash-Revision` and `X-RiskEngine-Report-Revision`. Keep both with
the preview. The report token binds the cash revision, portfolio ID, requested
report parameters and serialized report, including portfolio name and
currency. Calculation and revision lookup use the same SQLite read snapshot.

For export, send the same applied report parameters and
`X-RiskEngine-Expected-Report-Revision` with the preview token. Matching export
returns the existing JSON or Markdown artifact and both revision headers.
Mismatch returns HTTP 409 with
`{"detail":{"reason":"report_revision_mismatch"}}` and no attachment. An export
that overlaps a commit may still finish from its earlier snapshot if that
snapshot matches the token. Each returned artifact is bound to the snapshot it
represents. Existing clients that omit the headers retain existing behavior.
For v1 and legacy reporting, the guard uses the current database context and
same-snapshot report content. Independent external file changes and unsupported
SQLite writers remain outside the consistency guarantee.

React rechecks the server cash revision on focus and when entering a workspace
page. Other tabs send a hint after confirming a cash movement. The receiving
tab rechecks the server before using a new revision. A tab that has not observed
another tab's commit may retain its prior financial view. An export with an older
preview token still has to pass the server revision comparison.

The browser waits up to 30 seconds for a cash mutation, allowing headroom over
the measured five-second write on a 5,000-row cash ledger. A browser timeout
ends the wait and leaves the outcome uncertain. Check the original operation
before considering an exact replay, since the backend may still commit.
The observed cash-only median was 150 ms with 100 rows and 30 dates, 553 ms
with 1,000 rows and 180 dates, and 5.02 seconds with 5,000 rows and 720 dates.
The largest case can hold the writer longer than another submission's two-second
acquisition wait. A concurrent writer can receive a controlled contention result.

## Phase 2.7D manual Windows verification

Run from the repository root in Windows CMD. These commands use only disposable
databases. Stop on an unexpected path, schema, failed verification, or pending
maintenance marker. Wait for both launcher processes to exit after typing `stop`.

```cmd
set "CASH_TEST=%TEMP%\riskengine-cash-%RANDOM%-%RANDOM%"
set "CASH_V2=%CASH_TEST%\v2"
set "CASH_V1=%CASH_TEST%\v1"
.venv\Scripts\python.exe -B -m riskengine.db.lifecycle create --schema-version 2 --data-root "%CASH_V2%"
.venv\Scripts\python.exe -B -m riskengine.db.lifecycle inspect "%CASH_V2%\portfolio.db"
set "RISKENGINE_DEMO="
set "RISKENGINE_API_MODE="
set "RISKENGINE_DB=%CASH_V2%\portfolio.db"
set "RISKENGINE_WRITE_DATA_ROOT=%CASH_V2%"
dev.cmd
```

Expect schema 2. Create two USD portfolios. Open Transactions in the first.
Verify the empty ledger displays zero, then record `100.25` and another `50`.
Review before each confirmation and verify a balance of `150.25`. Try withdrawing
`151.00`, then withdraw `150.25`. Confirm the rejected movement adds no row and
the successful one leaves zero. Verify the second portfolio remains unchanged.
Use Tab and Enter to review a fractional entry, then cancel without saving.
Check both themes and a narrow viewport. Open Reports and confirm JSON exports
the validated preview. In a second tab, commit a cash movement and check that
the first tab refreshes its preview before offering the revised export.

Type `stop`, then create and verify a backup of the disposable v2 database:

```cmd
.venv\Scripts\python.exe -B -m riskengine.db.maintenance backup --data-root "%CASH_V2%"
set "CASH_BUNDLE="
for %F in ("%CASH_V2%\backups\backup-*.riskbackup") do @if exist "%~fF" set "CASH_BUNDLE=%~fF"
echo "%CASH_BUNDLE%"
.venv\Scripts\python.exe -B -m riskengine.db.maintenance verify "%CASH_BUNDLE%"
dev.cmd
```

Compare the bundle path with the backup command output before continuing. In
Chrome DevTools on Transactions, run this **only in the disposable session**
to drop the acknowledgement of the next successful cash POST:

```js
const normalFetch = window.fetch.bind(window);
window.fetch = async (url, options) => {
  const response = await normalFetch(url, options);
  if (options?.method === 'POST' && String(url).endsWith('/cash-flows') && response.ok) {
    window.fetch = normalFetch;
    throw new TypeError('Disposable acknowledgement loss');
  }
  return response;
};
```

Record a small deposit. Expect an uncertain status. Reload the same tab and use
**Check movement status**. Confirm the receipt clears the record and history has
one matching entry. Repeat the acknowledgement-loss setup and leave the second
movement unresolved. Stop the launcher, then restore the verified bundle:

```cmd
.venv\Scripts\python.exe -B -m riskengine.db.maintenance restore "%CASH_BUNDLE%" --data-root "%CASH_V2%" --confirm
dev.cmd
```

Use the newly launched tab to establish the session, then reload the original
tab to retain its session storage. Check the unresolved movement. Verify it is
fenced, review the restored history, and acknowledge that its earlier outcome
remains unconfirmed. The app must offer no replay against restored history.

Stop the launcher and create the disposable v1 fixture:

```cmd
.venv\Scripts\python.exe -B -c "import os,sys; from pathlib import Path; sys.path.insert(0,'tests'); from managed_fixtures import create_v1; print(create_v1(Path(os.environ['CASH_V1'])))"
set "RISKENGINE_DB=%CASH_V1%\portfolio.db"
set "RISKENGINE_WRITE_DATA_ROOT=%CASH_V1%"
dev.cmd
```

Create a USD portfolio. Transactions should show a zero cash summary and
offline upgrade guidance. Stop the launcher, then migrate and relaunch:

```cmd
.venv\Scripts\python.exe -B -m riskengine.db.maintenance migrate --data-root "%CASH_V1%" --confirm
dev.cmd
```

Verify cash entry is available, then stop. Clear the write opt-in and relaunch
with the same database to verify the read-only summary.

```cmd
set "RISKENGINE_WRITE_DATA_ROOT="
dev.cmd
```

After stopping the final run, clear the disposable selection with
`set "RISKENGINE_DB="`. A launcher readiness timeout calls for checking the
selected path and waiting for cleanup before retrying. Keep any maintenance
marker and its preserved artifacts for offline review.
