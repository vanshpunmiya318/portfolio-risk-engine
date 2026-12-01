# Instruments workspace

**Instruments** browses the entire selected database catalog, including before
the first portfolio exists. Search matches stored symbols, tickers and names
on the server. Load more follows the catalog cursor. Open an instrument to
see its identity, venue, provider state and exact ID. Inherited instruments may
have no known venue. Stored verification indicates a claim in the database.

On an eligible managed V3 database, choose **Start registration**, enter a
symbol, name, venue, asset type and listing reference, and review the exact
details before confirming. USD common stocks and ETFs are supported on Nasdaq
(XNAS), the New York Stock Exchange (XNYS), and NYSE Arca (ARCX). Sector is
optional. The application stores the listing reference as plain user-supplied
evidence without fetching it. Registration assigns no provider, downloads no
prices, establishes no corporate-action coverage and makes no purchase.

An exact existing listing links to the existing instrument. A conflicting
listing is rejected. A plausible match to an inherited ticker is also
rejected because its venue or listing identity is unresolved. Supported
read-only targets keep catalog browsing. Eligible managed V2 targets show
offline migration guidance. The browser does not migrate a database.

Before dispatch, the browser saves the exact command, operation ID, logical
database ID, and write epoch in `riskengine.catalog.pending.v1` in tab-scoped
session storage. This is separate from pending cash evidence. Storage
failure blocks dispatch. A lost or malformed acknowledgement leaves a
**Saved catalog registration** notice throughout the workspace. Reload or
renew the local session, then **Check catalog receipt**. An absent receipt
allows you to review and explicitly replay the saved command in the same
logical scope. Replay retains the original operation ID. A later exact-existing
result or failed retry leaves earlier uncertainty unresolved.

Restore rotates the write epoch and adoption assigns a different logical
identity. Both fence old evidence. You can inspect the current catalog or
explicitly acknowledge that the earlier result remains unknown. Clearing
storage or closing the tab can remove browser evidence. Durable receipts
remain part of the backed-up database history.

V3 browsing checks context and the append-only catalog revision before
combining pages or showing detail. A changed revision restarts search from
page one. If detail still sees a different revision after that restart, use
**Refresh catalog** to retry. Committed
acknowledgements refresh the current catalog. Cross-tab notifications prompt
a server recheck and carry no pending command or receipt. These signals cover
the supported append-only catalog behavior. Investment entry is unavailable.

## Disposable Windows verification

Run from the repository root in Windows CMD. Stop on an unexpected path,
diagnostic or schema. Use the tab opened by the launcher.

```cmd
set "C3_ROOT=%TEMP%\riskengine-c3-%RANDOM%-%RANDOM%"
mkdir "%C3_ROOT%"
.venv\Scripts\python.exe -m riskengine.db.lifecycle create --data-root "%C3_ROOT%\managed"
.venv\Scripts\python.exe -m riskengine.db.lifecycle inspect "%C3_ROOT%\managed\portfolio.db"
set "RISKENGINE_DEMO="
set "RISKENGINE_DB=%C3_ROOT%\managed\portfolio.db"
set "RISKENGINE_WRITE_DATA_ROOT=%C3_ROOT%\managed"
dev.cmd
```

1. Inspect should report schema **3**. Open **Instruments** before creating
   any portfolio and confirm the catalog is empty.
2. Register fictional **C3DEMO** as a common stock on XNAS, named
   **Disposable C3 Common Stock**, with reference **Fictional manual test evidence**.
   Register fictional **C3ETF** as an ETF on ARCX, named **Disposable C3 ETF**,
   with the same reference. Keep USD and leave sector empty. Confirm both
   records show their symbol, name, venue, type, currency, user-supplied
   identity, and unassigned provider.
3. Search for both symbols and open their details. Submit C3DEMO again with
   identical details to see the existing-record result. Repeat with a
   different name to see the listing conflict. Clear the search and verify
   the catalog still contains exactly two records.
4. Create a USD portfolio and deposit **$100** using the server’s current
   date. Verify **$100** recorded cash, zero trade rows and no holdings or
   fabricated prices. Type `stop` and wait for both services to exit.

```cmd
.venv\Scripts\python.exe -m riskengine.db.maintenance backup --data-root "%C3_ROOT%\managed"
set "C3_BUNDLE="
for %F in ("%C3_ROOT%\managed\backups\backup-*.riskbackup") do @if exist "%~fF" set "C3_BUNDLE=%~fF"
.venv\Scripts\python.exe -m riskengine.db.maintenance verify "%C3_BUNDLE%"
set "RISKENGINE_WRITE_DATA_ROOT="
dev.cmd
```

5. Verification should report schema **3**. Confirm catalog browsing and
   financial reads still work and Start registration is unavailable. Type
   `stop`, wait for both services to exit, and clear the CMD override with
   `set "RISKENGINE_DB="`. The disposable database and backup remain in place.
