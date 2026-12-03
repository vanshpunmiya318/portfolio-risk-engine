# V4 lifecycle and legacy projections

D3B2A provides a private, disposable V4 image context for engineering tests.
It can initialize an empty image or copy a validated standalone V3 source
through a read-only SQLite snapshot. The context owns the destination
directory and removes it on exit. DDL, membership initialization, schema
version, and validation share one transaction on the private image. A
failed transformation discards the staging image and leaves the source
unchanged.

The active accounting table remains `corporate_actions`. The four new
tables record the legacy projection version, its immutable members, its
accepted head, and bindings between accepted members and active rows.
An instrument without actions has an implicit empty projection and no
head. A legacy member records the original action ID, date, split type,
source and retrieval text, and the ratio's eight big-endian IEEE-754
binary64 bytes. The original action ID is provenance and has no foreign
key to the active row. A migrated image preserves all V3 rows, logical
database identity, write epoch, and financial and catalog receipts.
Legacy coverage remains unchanged and grants no trusted coverage.

The validator compares the schema to reference DDL and checks SQLite
integrity, foreign keys, V3 catalog invariants, and a two-way match
between active actions and accepted members. It walks projections,
actions and members a constant number of times and uses indexed lookups
for heads, bindings and member slots. Projection validation is
O(n log n) in the worst case for n projection and action records, in
addition to the whole-image SQLite and catalog checks.

V3's legacy table can contain invalid dates, nonnumeric or nonfinite
ratios, or binary source metadata despite its declared affinities.
These inputs fail private transformation with a diagnostic. Their
values are never rewritten. Existing valid positive binary64 values
are retained bit for bit.

## Managed operation

Fresh creation defaults to V3 and adoption defaults to V2. Explicit
`--schema-version 4` enables empty creation or adoption. A V4 source
requires an explicit V4 destination. Adoption issues a new logical ID
and a new epoch. An offline V3-to-V4 migration preserves both, as well
as all existing rows and receipts. Upgrade V1 to V2, then V2 to V3,
before a separate V3-to-V4 migration.

V4 backups use standalone snapshots and validate both SQLite integrity
and projection bindings. Ordinary restore accepts a V4 archive into
a V4 target. An archived V1, V2 or V3 image can replace a V4 target only
through explicit upgrade-and-restore to version 4. A V4 archive cannot
replace an older target. Restore uses the source logical identity when
present and rotates the write epoch. Historical receipts retain their
original keys.

Stop the application before offline replacement. Maintenance verifies
the safety archive and the active and replacement digests before
installation. If replacement is interrupted, keep the active image,
pending marker, backups and retained workspace together. Run
`check-active --confirm` only against that managed root. It verifies
the installed or original image and the recorded evidence before
clearing the marker. These safeguards coordinate cooperating processes
and do not guarantee recovery from power loss or external file edits.

V4 application access is read-only. Portfolio, cash, catalog, and
legacy write grants remain closed. Read-only receipt lookups still
check the current operation context. Replaying a mutation does not
authorize a write. Provider evidence remains absent. A later write
compatibility or provider intake phase needs separate approval.

## Windows CMD acceptance on a disposable root

Run from the project root with its existing Python and frontend
dependencies. Use a fresh path under your temporary directory.

```cmd
set "ACCEPT=%TEMP%\riskengine-v4-accept-%RANDOM%-%RANDOM%"
.venv\Scripts\python.exe -m riskengine.db.lifecycle create --schema-version 3 --data-root "%ACCEPT%"
set "RISKENGINE_DB=%ACCEPT%\portfolio.db"
set "RISKENGINE_WRITE_DATA_ROOT=%ACCEPT%"
set "RISKENGINE_DEMO="
node scripts\dev.mjs
```

Confirm V3 starts. Use the UI to create a USD portfolio, enter a
deposit, and register a fictional instrument. Record the portfolio,
cash, and catalog data displayed. Close the app with Ctrl+C and wait
for the launcher to finish. Verify an offline backup before migration.

```cmd
.venv\Scripts\python.exe -m riskengine.db.maintenance backup --data-root "%ACCEPT%"
set /p "V3_BACKUP=Paste the full V3 backup path: "
.venv\Scripts\python.exe -m riskengine.db.maintenance verify "%V3_BACKUP%"
.venv\Scripts\python.exe -m riskengine.db.maintenance migrate --to-version 4 --confirm --data-root "%ACCEPT%"
.venv\Scripts\python.exe -m riskengine.db.lifecycle inspect "%RISKENGINE_DB%"
node scripts\dev.mjs
```

Expect a verified schema 3 backup, a successful replacement with a
retained safety backup, and schema version 4 from inspection. Compare
Overview, Holdings, Transactions, Reports and Instruments with V3.
Check that portfolio, cash and registration actions are unavailable.
Stop the launcher before the next replacement.

```cmd
.venv\Scripts\python.exe -m riskengine.db.maintenance backup --data-root "%ACCEPT%"
set /p "V4_BACKUP=Paste the full V4 backup path: "
.venv\Scripts\python.exe -m riskengine.db.maintenance verify "%V4_BACKUP%"
.venv\Scripts\python.exe -m riskengine.db.maintenance restore "%V4_BACKUP%" --confirm --data-root "%ACCEPT%"
.venv\Scripts\python.exe -m riskengine.db.lifecycle adopt "%RISKENGINE_DB%" --schema-version 4 --data-root "%ACCEPT%-adopted"
```

Check identity and epoch in the V3 and V4 archives and the restored
and adopted images using read-only SQLite. Migration preserves both
values. Same-version restore preserves the archived logical identity
and changes the epoch. Adoption changes both. To print those tokens
from the restored and adopted disposable files in CMD:

```cmd
.venv\Scripts\python.exe -c "import sqlite3,sys,pathlib; print([(p,sqlite3.connect(pathlib.Path(p).as_uri()+'?mode=ro',uri=True).execute('SELECT hex(database_id),hex(active_write_epoch) FROM database_metadata').fetchone()) for p in sys.argv[1:]])" "%RISKENGINE_DB%" "%ACCEPT%-adopted\portfolio.db"
set "RISKENGINE_DB="
set "RISKENGINE_WRITE_DATA_ROOT="
set "RISKENGINE_DEMO="
set "V3_BACKUP="
set "V4_BACKUP="
set "ACCEPT="
```

Stop on a hash or schema mismatch, unexpected write capability, failed
verification, or a pending marker. Preserve the disposable root while
investigating. For a separate older-archive acceptance, run
`upgrade-and-restore "<verified older archive>" --to-version 4
--confirm-replace-history --data-root "<disposable V4 root>"` through the
maintenance module while the application is stopped.
