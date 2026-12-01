# Portfolio Risk Intelligence Engine

A Python-based portfolio analytics and risk intelligence project that evaluates historical ETF performance, downside risk, concentration, and benchmark-relative returns using market data, SQLite, and automated reporting.

## Project Overview

This project models a $100,000 buy-and-hold portfolio consisting of six exchange-traded funds (ETFs), with an initial investment date of January 2, 2024 and market observations through October 23, 2026.

It demonstrates an end-to-end analytical workflow: market data ingestion, transaction storage, portfolio valuation, quantitative risk measurement, performance attribution, visualization, and automated report generation.

## Portfolio Composition

| ETF | Exposure | Initial Target Weight |
|---|---|---:|
| SPY | US Large-Cap Equity | 30% |
| QQQ | US Growth Equity | 20% |
| IWM | US Small-Cap Equity | 15% |
| GLD | Gold | 15% |
| TLT | US Treasuries | 10% |
| XLE | Energy | 10% |

The portfolio uses whole-share purchases and retains uninvested cash.

## Key Results

Historical analysis from January 2024 through October 2026, using 705 aligned daily return observations.

| Metric | Diversified Portfolio | SPY Benchmark |
|---|---:|---:|
| Ending Value | $156,975.11 | $160,789.17 |
| Cumulative Return | 56.98% | 60.79% |
| Annualized Return | 17.49% | 18.50% |
| Annualized Volatility | 13.63% | 15.46% |
| Maximum Drawdown | 15.16% | 19.00% |
| Sharpe Ratio | 1.25 | 1.18 |

### Key Findings

- The diversified portfolio underperformed SPY by 3.81 percentage points in cumulative returns.
- Annualized volatility was 1.83 percentage points lower than SPY.
- Maximum drawdown was 3.84 percentage points lower than SPY.
- The portfolio achieved a higher historical Sharpe ratio (1.25 versus 1.18), assuming a 0% risk-free rate.
- Portfolio beta against SPY was approximately 0.81.
- Historical 95% daily Value at Risk (VaR) was 1.38%, while Conditional Value at Risk (CVaR) was 2.00%.

These findings illustrate the trade-off between absolute performance and historical risk-adjusted returns.

## Portfolio Visualizations

### Portfolio Growth vs SPY

![Portfolio Growth vs SPY](reports/equity_curves.png)

### Historical Drawdowns

![Historical Drawdowns](reports/drawdowns.png)

### Allocation Drift

![Allocation Drift](reports/allocation_drift.png)

### ETF Performance Attribution

![ETF Performance Attribution](reports/performance_attribution.png)

## Features

- Historical market data ingestion and storage
- SQLite-based portfolio and transaction management
- Cash-flow-aware portfolio return calculations
- Benchmark performance comparison
- Annualized volatility and maximum drawdown
- Historical Value at Risk and Conditional Value at Risk
- Portfolio beta and concentration analysis
- Security-level performance attribution
- Portfolio allocation drift visualization
- Automated Markdown reporting
- Automated testing with pytest

## Technology Stack

**Python · Pandas · NumPy · Matplotlib · SQLite · Tiingo · yfinance · pytest**

## Project Structure

```text
portfolio-risk-engine/
├── src/riskengine/
│   ├── db/           # Database models and transaction operations
│   ├── ingestion/    # Market data ingestion
│   └── risk/         # Risk, returns, attribution and reporting
├── scripts/          # Analysis and visualization scripts
├── tests/            # Automated test suite
├── reports/          # Generated reports and charts
├── data/             # Local databases (excluded from Git)
├── pyproject.toml
└── README.md
```

## Windows local quickstart

Requires Python 3.11 or later and Node.js/npm on PATH. From Windows CMD:

```cmd
git clone <repository-url>
cd portfolio-risk-engine
python -m venv .venv
.venv\Scripts\activate
python -m pip install -e ".[dev]"
cd frontend
npm.cmd ci
cd ..
```

Replace `<repository-url>` with the actual GitHub repository URL.

Provision a usable Portfolio Risk Engine SQLite database before starting. By default FastAPI opens
`data\historical_portfolio.db`. Historical database files are excluded from Git, and a fresh checkout
does not include a usable database. To use an existing database elsewhere, set `RISKENGINE_DB` to its path.
`RISKENGINE_DEMO=1` takes precedence over `RISKENGINE_DB` and selects `data\demo_portfolio.db`, which must also
be provisioned. Use `set "RISKENGINE_DEMO="` in CMD to clear demo mode.

```cmd
rem Optional: select a portfolio ID that exists in the chosen database on launch
set "VITE_PORTFOLIO_ID=1"
dev.cmd
```

Use the browser tab opened by `dev.cmd`. Before printing `Ready`, the launcher verifies database
readiness and waits for the current browser session to return its cookie in a successful
authenticated session check. The backend confirms this on its private launcher connection.
The displayed URL contains no launch code.
While FastAPI is running, http://127.0.0.1:8000/health checks process liveness and
http://127.0.0.1:8000/ready checks database access and required schema. If startup reports a database
problem, check which file the environment selects and whether it exists, is readable, and has the
application schema. An invalid configured portfolio is explained in the browser, where you can choose another one.
An empty database can pass readiness.
Type `stop` then Enter (or press Ctrl+C), wait for shutdown, and run `dev.cmd` again after changing settings.
See the [frontend README](frontend/README.md) for the seven routes and port overrides.

### Local access protection

`dev.cmd` runs both listeners on IPv4 loopback. Use the exact `127.0.0.1` address and configured
port. `localhost`, IPv6, other hosts and forwarded host overrides are rejected in protected mode.
The Vite proxy preserves the original Host. The API checks that Host and any supplied Origin
match the configured local access policy. Cross-site browser request metadata and null Origin
are rejected. Missing Origin is allowed for authorized reads and local probes. Cross-origin
requests receive no CORS grant.

The launcher opens the browser with a random, single-use launch code in the URL fragment.
It expires after three minutes and can be briefly visible in the Windows dispatch arguments and
browser navigation state. The app removes the fragment before exchanging the code in a request
header. The launcher does not print it. The backend issues an in-memory, host-only, HttpOnly,
SameSite=Strict session cookie scoped to `/api`. Development uses loopback HTTP, so the cookie
does not require HTTPS. A session lasts at most 12 hours and is invalidated on backend restart.
Refresh and other tabs in the same browser profile can reuse it.

Allow cookies for this local application and use the tab opened by `dev.cmd`. Browser authorization
must be confirmed within 30 seconds of dispatch. If it fails, the launcher reports the problem and
stops its servers. Check your browser's site-specific cookie settings and default browser setup,
then run `dev.cmd` again. On session loss the app clears its financial views on the next failed
request, focus check, or scheduled session check. Background tabs can delay the scheduled check.
Refresh if a new launcher tab already established a session. Otherwise restart `dev.cmd`.

All financial API routes, including report exports, require a valid session and use `no-store`.
`/health` and `/ready` remain session-independent under the local Host and Origin rules.
Interactive API docs and OpenAPI are hidden in protected mode. An unsafe API request
must use the exact browser Origin, a valid session, and the non-simple `X-RiskEngine-Request`
header. Portfolio creation and renaming are the supported browser changes.

Protected startup fails if its launcher configuration is unavailable. An explicit
`RISKENGINE_API_MODE=legacy-read-only` is available for isolated developer read-contract testing.
It bypasses local access guards and refuses unsafe HTTP methods. Keep it on loopback with disposable
data. The supported launcher always selects protected mode. The cookie and same-origin exchange
can be reused with future same-origin asset serving. Production packaging is separate work.

This protects against unrelated websites, cross-origin requests, CSRF, DNS rebinding, and direct
requests without the session. The application does not isolate other processes running as the same
OS user. Malware, a compromised browser or privileged extension, administrator access, and physical
access to an unlocked device are outside this boundary. Different browser-facing ports use
different cookie names, so legitimate instances with separate project directories and port pairs
can run in one browser profile. Cookies are scoped by host and path. Their names prevent collisions
between instances and do not provide confidentiality across TCP ports. A local process that owns
another port on the same host is outside this threat model.

### Set up a managed database

After installing the backend in `.venv`, run one of these commands from the repository root in
Windows CMD. Both create a new `%LOCALAPPDATA%\Portfolio Risk Engine\portfolio.db`.

```cmd
.venv\Scripts\python.exe -m riskengine.db.lifecycle create
.venv\Scripts\python.exe -m riskengine.db.lifecycle adopt "D:\My Portfolio\existing.db"
```

`create` starts with empty V3 tables. Pass `--schema-version 2` to create V2
explicitly or `--schema-version 3` to specify the current creation default.
`adopt` still defaults to V2 and copies a compatible v0, v1 or v2 database using a
SQLite snapshot, including committed WAL data visible to SQLite. It preserves the source
and copies the financial and reference records with their existing IDs. Both commands produce
a validated managed database with a new database identity and active write epoch. When
adopting v2, copied receipts retain their original epochs as historical records. They cannot
acknowledge operations in the adopted database's active epoch. Both
commands refuse to replace an existing database. Use `--data-root "D:\My Portfolio\Isolated"` after
the subcommand to choose a different absolute local directory outside the repository.

SQLite locates journal, WAL and shared-memory files using the database filename. Both
`adopt` and `inspect` reject a source with multiple filesystem hard links because SQLite
could read a different set of journal files and miss committed data. Use a standalone copy made
with a supported SQLite backup or export. Read-only WAL access preserves the source's financial
records and schema version. SQLite can still create sidecars or update shared-memory state.
The path checks address ordinary misuse and supported concurrent setup operations. They do not
provide isolation from arbitrary filesystem changes by another process running as the same OS user.

```cmd
.venv\Scripts\python.exe -m riskengine.db.lifecycle inspect "%LOCALAPPDATA%\Portfolio Risk Engine\portfolio.db"
set "RISKENGINE_DEMO="
set "RISKENGINE_DB=%LOCALAPPDATA%\Portfolio Risk Engine\portfolio.db"
dev.cmd
```

`inspect` checks compatibility and reports the schema version. The original V1 schema uses version
0. Managed v2 preserves the financial schema and adds metadata and operation receipts. Setup checks the
project's schema definitions conservatively and can reject customized schemas. Compatibility does
not require portfolio records or complete market-price history. Setup does not change the launcher's
default database selection or upgrade an existing database in place.

Inspection and maintenance recognize managed versions 1 and 2. Existing managed v1 databases
remain readable and support portfolio creation and renaming under the same protected write opt-in
as v2. Use the explicit offline migration below to upgrade an existing v1 database in place.
The application starts on either version without migrating it.

Adoption stops after 30 seconds of continuously reported SQLite backup contention. The timer
resets when backup makes progress, and individual SQLite calls can take additional time.
An abrupt interruption can leave an unpublished `.portfolio-setup-*.db` file. The next attempt uses
a new temporary filename. If cleanup fails, setup reports the retained path.

### Opt in to managed write access for development

A protected browser session authorizes API requests. The backend separately decides whether
its startup-selected database is eligible for writable connections. For a database provisioned
with `create` or `adopt`, use the following Windows CMD configuration:

```cmd
set "RISKENGINE_DEMO="
set "RISKENGINE_API_MODE="
set "RISKENGINE_DB=%LOCALAPPDATA%\Portfolio Risk Engine\portfolio.db"
set "RISKENGINE_WRITE_DATA_ROOT=default"
dev.cmd
```

For an isolated managed directory created with `--data-root`, set
`RISKENGINE_WRITE_DATA_ROOT` to that same absolute local directory and
`RISKENGINE_DB` to its `portfolio.db`. Clear the write opt-in with
`set "RISKENGINE_WRITE_DATA_ROOT="`. These are developer settings. The browser supports creating portfolios and renaming them.

Demo selection still takes precedence, followed by the explicit database override and the
historical default. Writable access requires protected mode and a match between the effective
explicit database and the opted-in managed path. Demo, historical default, and legacy-read-only
operation stay read-only. An arbitrary explicit database remains readable under the existing API
rules. The portfolio grant verifies managed V1, V2 or V3 schema compatibility.
The trusted startup opt-in authorizes the location. Startup creates and adopts no databases.

The boundary reuses the managed directory rules outside the repository, checks resolved paths,
and rejects links or unreliable identity on the target and its SQLite sidecars. Windows path
comparison follows Windows case rules. A directory alias resolving inside the repository still
fails the managed directory check. Authorization applies to the configured location, so a
compatible replacement at that location can be accepted between opens. Pathname identity
checks around opening do not pin the startup file. Keep the active database in place while
the application is running. Use the offline maintenance workflow below.
The boundary assumes the OS user trusts other processes that can change their files.
Supported legacy tools have their own version restrictions described below. External SQLite tools
and same-user file manipulation are outside those protections.

The write capability opens an existing file with SQLite URI `mode=rw` and checks its schema
and identity. Each connection verifies foreign-key enforcement, uses a two-second SQLite
busy timeout and leaves persistent journal mode alone. The lifecycle `inspect` command
also checks existing data integrity.

The file permission check and successful SQLite initialization establish prerequisites for
writing. A statement can still fail because of directory permissions, journal creation,
contention, disk conditions or other runtime errors. The timeout applies to SQLite lock
contention, with no overall deadline for a connection or transaction.

If SQLite reports that rollback journal recovery is required during read-only validation,
the connection boundary refuses writable access and leaves the database and journal intact.
Keep both files together and use the controlled offline recovery workflow below. Managed writes
reserve the adjacent ownership database's writer slot before the read-only probe and hold it
through transaction completion and connection cleanup. This prevents cooperating writers from
leaving a new journal between that probe and writable access. An existing rollback sidecar
also blocks writable access even if the probe can read through it. During process exit the
ownership and data locks can be released separately, and a live journal can then become hot.
Readers and online backups keep their shared ownership, and offline maintenance still requires
exclusive ownership.

External SQLite writers, older processes that do not take the writer slot, and raw connection
helpers used outside the managed boundary can bypass this coordination. SQLite can automatically
recover a hot journal that such a writer leaves after the probe. Stop those processes before
opening a managed database for writes. Ordinary WAL sidecars remain usable. If a rollback
sidecar persists after writers stop, keep it with the database and investigate offline.

### Manage local portfolios

The portfolio selector is shared across the seven pages. A valid explicit
`VITE_PORTFOLIO_ID` takes precedence at launch. If the configured ID is invalid, choose
manually. Without an explicit value, the app chooses ID 1 when available, then a sole
supported portfolio. With several other choices, select one to open the financial pages.
Selection stays in memory for the current database context. A portfolio switch resets
page controls. Renaming preserves the applied analysis and its draft controls.

An empty writable managed database shows the first-portfolio form. Create a portfolio in
USD or EUR, then use **Manage portfolios** to rename it. Names permit 1 to 80 normalized
characters, collapse whitespace, and are compared without case. International names may
use join controls. Unsafe formatting and invisible-only names are rejected. Existing
names and currencies, including legacy currencies, are preserved. Unsupported legacy IDs
are shown as exact diagnostics while supported IDs remain selectable. Read-only databases
can be viewed and switched. The directory reports an advisory write availability check.
The server still authorizes and validates the database for every write.

If a change loses its acknowledgement, choose **Check change status**. A directory refresh
can show the current data while the earlier change is still running. If execution has not
claimed the prepared ticket, **Close if unstarted** can permanently close it. A running
ticket remains blocked. If a result is no longer available after expiry, session loss or
restart, inspect the directory and explicitly acknowledge that the change may have saved
before submitting a new change. The browser never retries a write automatically.

A ticket admits at most one transaction executor entry within the issuing backend
generation. The backend retains running entries and keeps terminal outcomes for a
limited time. The tab stores an opaque pending marker before dispatch so a reload in that
tab can check the outcome. Clearing storage or closing the tab can lose the marker.
Other tabs can issue independent operations. A backend restart fences old tickets and can
lose the evidence needed to resolve a previous operation. The protocol has no durable
exactly-once guarantee and uses the existing managed database schema.

### Execute an application transaction

The generic internal `app.state.database_transactions.run(operation)` grant remains v1-only.
Portfolio creation and renaming use a separate V1/V2/V3 grant. Its fixed parameterized statements
can insert a portfolio or update its name. The protected local API verifies the request and session. The managed
database capability verifies the startup-selected target. The executor then acquires a fresh
connection and begins `BEGIN IMMEDIATE` before invoking the synchronous operation. Put
state-dependent financial reads and validation inside that callback so they share the same
snapshot as the writes. Raise `MutationRejected` to reject invalid financial state or input.

The callback receives a thread-bound `Transaction` with
`execute(sql, parameters=())`, which returns materialized rows as tuples. Return plain
scalar data or lists, tuples and string-keyed dictionaries of plain data. Live database
resources and asynchronous operations are rejected. SQLite's authorizer limits callback
SQL to data statements and blocks transaction control, savepoints, attachments, PRAGMAs
and schema changes. A statement failure or interruption poisons the transaction even if the
callback catches it. Interruption exceptions retain their original type. The handle expires
when the callback exits. Nested executor calls in the
same execution context fail immediately. Keep callbacks short and synchronous on one worker
thread, with no spawned transaction workers or external side effects.

SQLite's write reservation serializes writers for the same database across connections and
processes. The executor uses SQLite's lock and performs no automatic retry. It commits only after
successful callback execution and result validation. It attempts rollback on failure and
always attempts connection cleanup. `TransactionError` reports a reason, phase and outcome.
`not_started` and `rolled_back` describe confirmed outcomes. `unknown` covers failures
where the transaction state does not establish what persisted. A cleanup failure after a
successful commit reports `committed`. Portfolio management can return the retained result
when the executor confirms commit. An `unknown` outcome needs explicit reconciliation.
Log primary and secondary errors internally and omit their raw causes from public errors.

These rules govern supported application callbacks. Same-user file manipulation and trusted
process internals remain outside the boundary.

#### Internal durable receipt foundation

Managed v2 has a private receipt executor and reusable protected HTTP helpers.
The cash-flow routes bind a server-defined command and a validated
portfolio scope. They check the session, exact Origin and request proof for writes, and recheck
the session and physical database context inside the reserved transaction. Local authorization
covers the startup-selected database and provides no independent per-user portfolio tenancy.
The protected production API supports deposits, withdrawals, and cash receipt lookup.
In React, open **Transactions** and choose **Record cash movement**. The cash
summary shows recorded cash including trade costs and proceeds, alongside net
external contributions through the displayed UTC cutoff. It can be available
without market prices. Confirm each deposit or withdrawal after reviewing the
portfolio, amount, currency and date. For recovery, supported currencies, and
disposable Windows verification, see the
[cash-flow workflow and integration contract](docs/cash-flow-api.md).

The protected read-only instrument catalog searches and inspects records in
the selected database using stable decimal-string identifiers. It preserves
inherited metadata and identifies known simulated demo records. See the
[local catalog API](docs/instrument-catalog.md) for pagination, supported
database modes and identity limitations.

An operation is bound to a database identity, active write epoch and nonzero 16-byte
client operation ID. Within that scope the executor permits at most one committed effect
for a matching operation ID and canonical command. It can return a retained committed
acknowledgement after a dropped response or backend restart. Another operation ID is an
independent command even when the fields are identical.

Fingerprint version 1 uses SHA-256 over an ordered UTF-8 JSON tuple with the operation
kind, portfolio ID, effect table, and every declared field name, type and value. It
excludes the receipt key, session credentials and transport metadata. Dates require
canonical YYYY-MM-DD text. Unicode preserves exact code points and rejects NUL and
unpaired surrogates. Numbers use exact integer ratios, so an integer and its equal
floating-point value match, and negative zero matches zero. Non-finite values and
integer inputs to REAL fields that would lose precision are rejected. This encoding
adds no financial rounding rule.

After taking the managed write reservation, the executor rechecks the database and
portfolio scope. A matching receipt returns the recorded effect ID without running the
effect again. Reusing the key with different command semantics conflicts. New operations
use a fixed parameterized append statement and insert the receipt in the same
transaction. The executor owns commit and rollback. A failed effect or receipt insert
cannot commit the other.

Status is scoped to the current database identity, epoch and authorized portfolio.
An absent receipt means no committed receipt was visible in that snapshot. A competing
writer may still commit, and an unavailable database leaves the outcome unknown. Reconcile
an uncertain result by checking status or explicitly replaying the same key and command.
A new key can create a second effect. The integration performs no automatic mutation retries,
replacement key issuance or rebinding to a new database identity or epoch. Keys are retained
without automatic pruning.

Supported restore fences the previous epoch and retains historical receipts. A request
bound to an old epoch cannot execute after restore. Deliberately binding the same bytes
to the new epoch creates a different key. Unsupported external writers or exact database
copies are outside the guarantee. These tests establish SQLite transaction and restart
behavior within the supported filesystem and maintenance model.

#### Supported writer policy

| Writer | Changes | Managed database policy |
| --- | --- | --- |
| Protected portfolio API | Portfolio creation and name changes | Narrow grant and process-local one-use tickets on V1, V2 and validated V3 |
| Protected cash-flow API | Append-only deposits and withdrawals using fixed durable commands | Writable V2 and validated V3, with USD or EUR portfolio currency |
| Legacy database helpers and opt-in Streamlit transaction form | Ledger writes, portfolio or instrument metadata, and price insertion | v0/v1 only. Streamlit analytics remain readable |
| Yahoo and Tiingo ingestion, and `scripts/update_market_prices.py` | Instrument metadata and prices. Tiingo also writes corporate actions and coverage | v0/v1 only. A validated v2 market-data and corporate-action writer policy is a future dependency |
| Demo and historical builders, and legacy schema initialization | Schema, portfolio and instrument metadata, ledger and prices, and ingestion where used | Legacy targets only. Builders refuse existing destination databases |
| Lifecycle and maintenance CLIs | Provisioning, adoption, backup, verification, migration, restore and journal recovery | Version-specific validation, ownership and offline maintenance rules below |

The legacy price updater publishes its pre-update snapshot without replacing an existing file.
A filename collision leaves both the prior backup and the source database intact.

### Back up, migrate, restore, or recover a managed database

#### Explicit V3 lifecycle and application support

Fresh managed creation defaults to V3. Adoption continues to default to V2.
Specify `--schema-version 3` for V3 adoption. An existing V2 database can be
upgraded through explicit offline migration. Application startup never migrates a database. Validated V3 supports
the existing portfolio directory, financial reads, reports and read-only instrument
catalog. The protected local application can create and rename portfolios and record
USD or EUR deposits and withdrawals on eligible V3 targets. Select V3 without a
write root for read-only access. The Instruments page browses the entire catalog
and supports manual registration through the protected API on eligible targets.
Provider assignment and investment entry remain future work. Fresh V3 creation
leaves the catalog and financial ledgers empty.
See the [catalog workspace and disposable verification](docs/instrument-workspace.md).

V2-to-V3 migration preserves the logical database identity, active write epoch,
existing financial effects and receipt fingerprints. Restart the app, renew the
local session and refresh the transport context before checking or explicitly
replaying an unresolved cash operation. Keep its original operation key, identity
and epoch. Restore rotates the epoch and adoption also issues a new database
identity, so original operations remain fenced even when their historical receipts
are preserved. Regenerate report previews after restarting or changing databases.

V3 public admission validates the schema, integrity and catalog at the first
read for the selected image. It rechecks file identity, the schema cookie and
logical metadata on subsequent reads, and validates again when those change.
Protected writes revalidate the image under the cooperating writer reservation.
Use offline maintenance for changes by other tools. The admission cache and
cash-only revision do not detect arbitrary in-place edits by external writers.

See [the disposable Windows CMD and browser verification procedure](docs/v3-verification.md).

Run these commands from the repository root. Replace the examples with dedicated
local paths outside the repository. Stop `dev.cmd` and all cooperating users of
the target before migration, restore, journal recovery or acknowledgement. The
ordinary V1-to-V2 migration command still runs without `--to-version`.

```cmd
.venv\Scripts\python.exe -m riskengine.db.lifecycle create --schema-version 3 --data-root "D:\Sandbox\V3"
.venv\Scripts\python.exe -m riskengine.db.lifecycle inspect "D:\Sandbox\V3\portfolio.db"
.venv\Scripts\python.exe -m riskengine.db.lifecycle adopt "D:\Sandbox\source.db" --schema-version 3 --data-root "D:\Sandbox\AdoptedV3"
.venv\Scripts\python.exe -m riskengine.db.maintenance migrate --to-version 3 --data-root "D:\Sandbox\ExistingV2" --confirm
.venv\Scripts\python.exe -m riskengine.db.maintenance backup --data-root "D:\Sandbox\V3"
.venv\Scripts\python.exe -m riskengine.db.maintenance verify "D:\Sandbox\backup.riskbackup"
.venv\Scripts\python.exe -m riskengine.db.maintenance restore "D:\Sandbox\v3-backup.riskbackup" --data-root "D:\Sandbox\V3" --confirm
.venv\Scripts\python.exe -m riskengine.db.maintenance upgrade-and-restore "D:\Sandbox\older-backup.riskbackup" --data-root "D:\Sandbox\V3" --confirm-replace-history
.venv\Scripts\python.exe -m riskengine.db.maintenance recover --data-root "D:\Sandbox\V3" --confirm
.venv\Scripts\python.exe -m riskengine.db.maintenance check-active --data-root "D:\Sandbox\V3" --confirm
```

Explicit V3 adoption accepts supported legacy, V1, V2 and V3 sources. Omitting
`--schema-version 3` for a V3 source is rejected. Adoption copies the source
snapshot, including committed WAL data where applicable, and gives the new target
a fresh logical identity and epoch. Same-history migration preserves both tokens.
Restoring V2 or V3 history carries the source identity and rotates the epoch.
Upgrading a restored V1 image creates a fresh identity and epoch. Epoch allocation
excludes the source and displaced active epochs where present and historical
epochs in both receipt domains. Existing receipts remain unchanged.

| Verified backup | V1 target | V2 target | V3 target |
| --- | --- | --- | --- |
| V1 | V1 restore | Restores as V2 | Explicit upgrade-and-restore to V3 |
| V2 | Restores as V2 | V2 restore | Explicit upgrade-and-restore to V3 |
| V3 | Rejected | Rejected | V3 restore |

Upgrade-and-restore replaces the active history. An older source can lack V3
listings, mappings and catalog receipts. The displaced V3 history remains in the
verified `pre-restore-*.riskbackup`, with no merge into the replacement. Migration
also retains a verified pre-migration backup. Backup format version 1 is unchanged.

Pending maintenance blocks application startup. Preserve the marker, backup,
staging workspace and any SQLite sidecars until the outcome is verified. Use
`recover` only for SQLite-confirmed hot rollback journals. Use `check-active`
to acknowledge an already accepted digest. It validates the recorded version,
backup and source evidence where required. An unknown image or missing evidence
stays unresolved. Manually deleting the marker removes the startup guard's
evidence of an interruption. This protocol assumes cooperating writers and a
local filesystem. Physical power loss and manual tampering are outside the
verified model.

V2-to-V3 migration records `schema_transition: [2, 3]` and the `safety_backup`
basename alongside the existing image hashes. V3 restore records `[3, 3]` and
`restore_evidence` containing the retained `workspace` basename, `source_version`,
`database_id` and new `epoch`. V3 hot-journal recovery records `recovery_evidence`
with the preserved `directory` basename and `database` and `journal` SHA-256
hashes. Keep these files together. Existing V1/V2 markers keep their format.

#### Existing V1 and V2 maintenance workflow

Run these commands from the repository root in Windows CMD. With no `--data-root`, the
maintenance CLI uses `%LOCALAPPDATA%\Portfolio Risk Engine\portfolio.db`. An isolated root must
be the same absolute local directory used during provisioning or adoption. Maintenance uses
this explicit target and the managed path, identity, schema and sidecar rules. Browser request
credentials and `RISKENGINE_DB` do not select a maintenance target.

```cmd
.venv\Scripts\python.exe -m riskengine.db.maintenance backup
.venv\Scripts\python.exe -m riskengine.db.maintenance backup --data-root "D:\Sandbox\Portfolio"
.venv\Scripts\python.exe -m riskengine.db.maintenance verify "D:\Sandbox\Portfolio\backups\BACKUP-NAME.riskbackup"
```

Backup works while the supported application is running. SQLite's backup API copies a
consistent committed snapshot, including committed records still in the WAL, while excluding
uncommitted writes. The snapshot can precede later commits. SQLite backup cancels after
30 seconds of continuous reported BUSY/LOCKED contention, with no overall wall-clock deadline.
The source journal mode stays unchanged. The published `.riskbackup` is a single ZIP bundle
containing a standalone rollback-journal-format `portfolio.db` and a versioned manifest
with UTC time, schema version, size and SHA-256. The local `backups` directory uses UTC
names with random suffixes, and publication refuses collisions. Verification checks the
manifest, digest, declared schema version, `integrity_check` and `foreign_key_check` in
disposable storage. Format version 1 supports managed V1, V2 and V3 images. V2 and V3
backups retain the identity, epoch and receipt rows unchanged. These checks establish compatibility
and consistency. Verification and restore
reject archived WAL-mode images because the bundle must contain a complete database image
without sidecars. Live WAL-mode
databases remain supported as backup sources. Verification and restore need temporary disk
space for a full extracted image, and restore also retains a separate safety backup.
SHA-256 provides no provenance if someone can rewrite both parts of the bundle. Financial
records can be structurally valid and still contain bad inputs.
Use lifecycle adoption for standalone SQLite files.

**Backups and preserved recovery files contain private financial information.** Keep them in
storage you control. A backup on the same physical disk offers no protection from disk failure
or device loss. Keep an independent copy accordingly.

For migration, restore or recovery, stop `dev.cmd` and wait for backend and frontend shutdown. Stop any
direct API servers, Streamlit instances, lifecycle inspect or adoption commands, and external
SQLite tools using the database. FastAPI reserves the canonical `portfolio.db` location for
managed readers and holds shared ownership on the adjacent `.portfolio-access.lock` before
starting, even when started from another checkout. Startup fails if ownership cannot be
established or maintenance is pending. This coordination only affects the ownership file.
The existing managed write policy separately determines where application or maintenance
writes are allowed. Online backup also takes shared ownership. Offline maintenance takes
exclusive ownership with bounded SQLite lock waits. The OS releases ownership
on process exit. Leave the ownership database in place. Streamlit, lifecycle commands
and external SQLite tools are outside this protocol. It assumes cooperating application
processes and a local filesystem with reliable SQLite locking.

```cmd
.venv\Scripts\python.exe -m riskengine.db.maintenance migrate --data-root "D:\Sandbox\Portfolio" --confirm
.venv\Scripts\python.exe -m riskengine.db.maintenance restore "D:\Sandbox\Portfolio\backups\BACKUP-NAME.riskbackup" --data-root "D:\Sandbox\Portfolio" --confirm
.venv\Scripts\python.exe -m riskengine.db.maintenance recover --data-root "D:\Sandbox\Portfolio" --confirm
.venv\Scripts\python.exe -m riskengine.db.maintenance check-active --data-root "D:\Sandbox\Portfolio" --confirm
set "RISKENGINE_DEMO="
set "RISKENGINE_DB=D:\Sandbox\Portfolio\portfolio.db"
dev.cmd
```

Run only the maintenance command appropriate for the situation.

- **Migrate** upgrades an existing managed v1 database offline. It keeps a verified
  `pre-migration-*.riskbackup` in v1 format, builds the v2 replacement on the same volume
  with a new database identity and write epoch, and verifies it before replacing the active
  file. A repeated migration against v2 is refused without changing its identity or epoch.
- **Restore** requires an existing, valid active database without SQLite sidecars. Close every
  SQLite user and allow SQLite to checkpoint or cleanly close before retrying. Keep any remaining
  WAL, SHM, or journal with the database and investigate it offline. Restore verifies the selected
  bundle, retains a verified `pre-restore-*.riskbackup`, prepares the replacement on the same
  volume, and verifies the active database after replacement. A missing or damaged target is
  refused so the workflow cannot discard the only recoverable copy.
- **Restore versions** are explicit. A v1 bundle restored over v1 stays v1. A v1 bundle
  restored over v2 is upgraded in staging with a new identity and epoch. A v2 bundle
  restored over either version stays v2, retains the bundle's database identity and
  historical receipts, and receives a fresh active epoch. The bundle stays intact. There
  is no in-place downgrade. Older tools require a compatible retained v1 bundle and v1
  installation, with later v2 history preserved separately.
- **Recover** supports a single-database hot rollback journal from the supported application.
  Use it only when the journal belongs to that database and no attached-database transaction was
  involved. It preserves the original database and journal bytes together under `recovery`,
  rehearses recovery on a disposable copy with matching basenames, and invokes SQLite's own
  recovery on the active file only after validating the rehearsal. It checks the result against
  the rehearsal and retains the original pair. V2 recovery preserves the identity and
  epoch of the recovered history, as does ordinary restart. This workflow does not salvage damaged databases,
  repair foreign-key violations, or recover arbitrary WAL or multi-database transactions.
- **Check active** acknowledges a pending maintenance outcome only after validating the active
  database and matching the verified original or expected activated-image SHA-256. Migration
  and restore record the source image digest and safety backup image digest separately. Those
  digests alone cannot authorize acknowledgement. For recovery, only the verified
  rehearsal digest is eligible. An interrupted or unverified replacement or recovery
  leaves a marker that blocks normal startup. Keep the bundle, safety backup, marker, and any
  staged or recovery evidence together. If acknowledgement fails, leave the database offline for inspection.
  Do not retry replacement blindly or remove journals manually.

Temporary files and a pending marker make failure states observable on a cooperating local
filesystem. They do not provide verified power-loss durability or protection from arbitrary
same-user file changes. Scheduling, retention, encryption, cloud sync and off-device backup
management remain outside this CLI.

Run the write-boundary tests with
`.venv\Scripts\python.exe -m pytest tests\test_application_writes.py -q`.
If overriding pytest's temporary root, use a unique disposable directory outside the repository.
Pytest can retain an explicit `--basetemp` between runs. Clean up only artifacts owned by that run.

### Verify managed v2 on Windows

Run these commands one line at a time in Windows CMD from the repository root. Choose a fresh
temporary root. Stop if a command fails, a target already exists, the launcher selects any
database other than the disposable one, or the reported schema differs from the expected
version. Keep any pending maintenance marker and preserved files for diagnosis.

```cmd
set "PHASE26_ROOT=%TEMP%\riskengine-phase26-%RANDOM%-%RANDOM%"
set "PHASE26_V2=%PHASE26_ROOT%\v2"
set "PHASE26_V1=%PHASE26_ROOT%\v1"
mkdir "%PHASE26_ROOT%"
.venv\Scripts\python.exe -m riskengine.db.lifecycle create --schema-version 2 --data-root "%PHASE26_V2%"
.venv\Scripts\python.exe -m riskengine.db.lifecycle inspect "%PHASE26_V2%\portfolio.db"
set "RISKENGINE_DEMO="
set "RISKENGINE_API_MODE="
set "RISKENGINE_DB=%PHASE26_V2%\portfolio.db"
set "RISKENGINE_WRITE_DATA_ROOT=%PHASE26_V2%"
dev.cmd
```

Expect schema 2 and the launcher's protected browser launch. In the empty-state portfolio
form create `Disposable V2` with currency USD. Select it, rename it to `Disposable V2 Renamed`,
and confirm the selector and current page reflect the same portfolio. Type `stop` in the
launcher and wait for both servers to exit. Back up and verify the disposable database.

```cmd
.venv\Scripts\python.exe -m riskengine.db.maintenance backup --data-root "%PHASE26_V2%"
set "PHASE26_BUNDLE="
for %F in ("%PHASE26_V2%\backups\backup-*.riskbackup") do @if exist "%~fF" set "PHASE26_BUNDLE=%~fF"
echo "%PHASE26_BUNDLE%"
.venv\Scripts\python.exe -m riskengine.db.maintenance verify "%PHASE26_BUNDLE%"
.venv\Scripts\python.exe -m riskengine.db.maintenance restore "%PHASE26_BUNDLE%" --data-root "%PHASE26_V2%" --confirm
.venv\Scripts\python.exe -m riskengine.db.lifecycle inspect "%PHASE26_V2%\portfolio.db"
dev.cmd
```

Confirm the bundle path matches the backup command output before verifying. Expect a verified
schema-2 bundle and SHA-256, a restored schema-2 active database and a preserved safety image.
Confirm `Disposable V2 Renamed` is still listed, rename it again and create a second
portfolio. Type `stop` and wait for both servers to exit.

The following checkout-only test fixture creates a genuine v1 database. It does not drive
public provisioning and refuses an existing target.

```cmd
.venv\Scripts\python.exe -B -c "import os,sys; from pathlib import Path; sys.path.insert(0,'tests'); from managed_fixtures import create_v1; print(create_v1(Path(os.environ['PHASE26_V1'])))"
.venv\Scripts\python.exe -m riskengine.db.lifecycle inspect "%PHASE26_V1%\portfolio.db"
set "RISKENGINE_DB=%PHASE26_V1%\portfolio.db"
set "RISKENGINE_WRITE_DATA_ROOT=%PHASE26_V1%"
dev.cmd
```

Expect schema 1. Create `Before migration`, rename it to `V1 retained`, then type
`stop` and wait for both servers to exit before migrating.

```cmd
.venv\Scripts\python.exe -m riskengine.db.maintenance migrate --data-root "%PHASE26_V1%" --confirm
.venv\Scripts\python.exe -m riskengine.db.lifecycle inspect "%PHASE26_V1%\portfolio.db"
dev.cmd
```

Expect a verified active schema-2 database and a preserved v1 image. Confirm `V1 retained`
is still listed, rename it and create another portfolio. Type `stop` and wait for both servers
to exit. Clear the test selection for the current CMD session.

```cmd
set "RISKENGINE_DB="
set "RISKENGINE_WRITE_DATA_ROOT="
```

### Run Tests

```cmd
python -m pytest tests\ -q -m "not network"
```

### Historical Data

The historical portfolio database is not included in the repository. Historical data ingestion uses Tiingo and requires an API key.

The historical portfolio builder is available at:

```text
scripts/build_historical_portfolio.py
```

The generated historical portfolio report is available at:

```text
reports/portfolio_intelligence_report.md
```

The portfolio builder creates a new local historical database and should not be rerun against an existing database without reviewing its initialization behavior.

## Methodology and Limitations

- The portfolio follows a buy-and-hold investment strategy.
- Performance is calculated from historical market observations.
- Portfolio returns account for external cash flows.
- The SPY benchmark uses raw closing prices rather than dividend-adjusted total returns.
- Dividends and distributions are not explicitly modeled in the benchmark comparison.
- Annualization assumes 252 trading days per year.
- The Sharpe ratio assumes a 0% annual risk-free rate.
- Concentration metrics exclude uninvested cash.
- Exposure classifications describe investment styles and asset classes, not necessarily underlying industry-sector allocations.
- Historical risk measurements do not guarantee future performance.

## Detailed Report

See [Portfolio Intelligence Report](reports/portfolio_intelligence_report.md) for the complete risk assessment, performance comparison, exposure analysis, and visualizations.

---

*This project is intended for portfolio analytics, financial risk analysis, and educational demonstration. It is not investment advice.*
