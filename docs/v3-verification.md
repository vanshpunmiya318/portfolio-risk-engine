# Managed V3 verification on Windows

Run in Windows CMD from the repository root. This procedure uses a disposable
database. After each launch, type `stop` and wait for both services to exit
before continuing with offline commands. Stop on any failed command or unexpected
database path or schema.

```cmd
set "PRE_V3=%TEMP%\riskengine-v3-%RANDOM%-%RANDOM%"
mkdir "%PRE_V3%" && .venv\Scripts\python.exe -m riskengine.db.lifecycle create --data-root "%PRE_V3%\managed"
set "PRE_V3_DATA=%PRE_V3%\managed"
.venv\Scripts\python.exe -m riskengine.db.lifecycle inspect "%PRE_V3_DATA%\portfolio.db"
set "RISKENGINE_DEMO="
set "RISKENGINE_DB=%PRE_V3_DATA%\portfolio.db"
set "RISKENGINE_WRITE_DATA_ROOT=%PRE_V3_DATA%"
dev.cmd
```

Inspect should report schema **2**. In the browser create **Migration check**
in USD. In Transactions record a deposit of **1000** using the server's current
date. The balance and net external contributions should each show **$1,000.00**.
Stop the application.

```cmd
.venv\Scripts\python.exe -m riskengine.db.maintenance backup --data-root "%PRE_V3_DATA%"
set "PRE_V3_BUNDLE="
for %F in ("%PRE_V3_DATA%\backups\backup-*.riskbackup") do @if exist "%~fF" set "PRE_V3_BUNDLE=%~fF"
.venv\Scripts\python.exe -m riskengine.db.maintenance verify "%PRE_V3_BUNDLE%"
.venv\Scripts\python.exe -m riskengine.db.maintenance migrate --to-version 3 --data-root "%PRE_V3_DATA%" --confirm
.venv\Scripts\python.exe -m riskengine.db.lifecycle inspect "%PRE_V3_DATA%\portfolio.db"
dev.cmd
```

Verify should report V2 and inspect should now report **3**. Open the renewed
browser session. Select **Migration check** and confirm the original deposit
and **$1,000.00** summary. Record **125** as a deposit and **40** as a
withdrawal using the current date. The three rows should give **$1,085.00**
for both balance and net external contributions. Create an EUR portfolio
named **V3 check**, rename it **V3 renamed**, and verify that switching back
preserves the USD history. Stop the application.

```cmd
.venv\Scripts\python.exe -m riskengine.db.maintenance backup --data-root "%PRE_V3_DATA%"
set "PRE_V3_SNAPSHOT="
for /f "delims=" %F in ('dir /b /a:-d /o:-d "%PRE_V3_DATA%\backups\backup-*.riskbackup"') do @if not defined PRE_V3_SNAPSHOT set "PRE_V3_SNAPSHOT=%PRE_V3_DATA%\backups\%F"
echo "%PRE_V3_SNAPSHOT%"
.venv\Scripts\python.exe -m riskengine.db.maintenance verify "%PRE_V3_SNAPSHOT%"
dev.cmd
```

Verify should report **3**. Record one more USD deposit of **5** and confirm
**$1,090.00**, then stop the application. Restore the verified V3 snapshot
and start the application without write authorization.

```cmd
.venv\Scripts\python.exe -m riskengine.db.maintenance restore "%PRE_V3_SNAPSHOT%" --data-root "%PRE_V3_DATA%" --confirm
.venv\Scripts\python.exe -m riskengine.db.lifecycle inspect "%PRE_V3_DATA%\portfolio.db"
set "RISKENGINE_WRITE_DATA_ROOT="
dev.cmd
```

Inspect should still report **3**. In the renewed browser session confirm
**V3 renamed** is listed, the USD portfolio has three movements and both
cash totals are **$1,085.00**, and portfolio management and cash entry are
unavailable while financial reads work. Stop the application. Clear the
disposable database override in this CMD session with `set "RISKENGINE_DB="`.
