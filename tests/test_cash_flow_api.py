from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import date
from http.client import HTTPConnection
from pathlib import Path
import os
import json
import sqlite3
import subprocess
import sys
from threading import Event

import pytest

from managed_fixtures import create_v1
from riskengine.api import cash_flows, main
from riskengine.db import lifecycle, maintenance
from riskengine.db.connection import get_connection
from test_local_access import BROWSER_HOST, issue_cookie, serving
from test_api_cache_policy import request as asgi_request
from test_portfolio_management import call, execute, prepare


BASE = "/api/portfolios/1/cash-flows"
AS_OF = "2026-01-08"
REV_HEADERS = {"X-RiskEngine-Report-Revisions": "1"}
REPORT = "/api/portfolios/1/report?start_date=2026-01-05&end_date=2026-01-08"
EXPORT = "/api/portfolios/1/report/export?format=markdown&start_date=2026-01-05&end_date=2026-01-08"


def seed(path):
    with closing(get_connection(path)) as db, db:
        db.execute("INSERT INTO portfolios VALUES (1, 'Cash', 'USD'), (2, 'Other', 'EUR'), (3, 'Inherited', 'GBP')")


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = lifecycle.create_database(tmp_path / "managed", schema=2)
    seed(path)
    monkeypatch.setenv("RISKENGINE_DB", str(path))
    monkeypatch.setenv("RISKENGINE_WRITE_DATA_ROOT", str(path.parent))
    monkeypatch.delenv("RISKENGINE_DEMO", raising=False)
    return path


def availability(port, cookie, portfolio=1):
    return call(port, cookie, f"/api/portfolios/{portfolio}/cash-flows/availability")


def submit(port, cookie, binding, *, amount="100.25", kind="deposit", day="2026-01-05", key=1, base=BASE):
    return call(port, cookie, base, "POST", dict(
        binding, amount=amount, kind=kind, date=day, operation_id=f"{key:032x}",
    ))


def lookup(port, cookie, binding, key=1, base=BASE):
    return call(port, cookie, f"{base}/operations/{key:032x}", **{
        "X-RiskEngine-Database-Context": binding["context"],
        "X-RiskEngine-Database-Id": binding["database_id"],
        "X-RiskEngine-Write-Epoch": binding["write_epoch"],
    })


def summary(port, cookie, *, cutoff=AS_OF, portfolio=1):
    return call(port, cookie, f"/api/portfolios/{portfolio}/cash-flows/summary?as_of={cutoff}")


def revision(port, cookie, portfolio=1):
    code, _, body = call(port, cookie, f"/api/portfolios/{portfolio}/cash-flows/revision")
    assert code == 200
    return body["cash_revision"]


def assert_error(response, status, reason, outcome):
    assert response[0] == status
    assert response[1]["cache-control"] == "no-store"
    assert response[2] == {"reason": reason, "attempt_outcome": outcome, "operation_status": "unresolved"}


def test_entry_summary_revision_and_replay(ledger, monkeypatch):
    monkeypatch.setattr(cash_flows, "utc_today", lambda: date(2026, 1, 8))
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        code, headers, available = availability(port, cookie)
        assert code == 200 and headers["cache-control"] == "no-store"
        assert available["available"] and available["today"] == AS_OF
        binding = available["binding"]
        assert availability(port, cookie, 3)[2]["reason"] == "unsupported_cash_currency"
        assert_error(availability(port, cookie, 99), 404, "portfolio_unavailable", None)
        assert_error(availability(port, cookie, 2**53), 422, "invalid_cash_input", None)
        initial = summary(port, cookie)[2]
        untouched = summary(port, cookie, portfolio=2)[2]
        assert initial["cash_balance"] == initial["net_external_contributions"] == 0
        assert initial["cash_revision"] == revision(port, cookie)
        first = submit(port, cookie, binding)
        assert first[0] == 200 and first[2] == {
            "status": "committed", "operation_id": f"{1:032x}", "portfolio_id": 1,
            "kind": "deposit", "cash_flow_id": "1",
        }
        funded = summary(port, cookie)[2]
        assert funded["cash_balance"] == funded["net_external_contributions"] == 100.25
        assert funded["cash_revision"] != initial["cash_revision"]
        assert submit(port, cookie, binding, amount="000100.2500")[2] == first[2]
        assert lookup(port, cookie, binding)[2] == first[2]
        assert lookup(port, cookie, binding, base=BASE.replace("/1/", "/2/"))[2]["status"] == "absent"
        assert revision(port, cookie) == funded["cash_revision"]
        assert_error(submit(port, cookie, binding, amount="100.26"), 409, "operation_conflict", "rolled_back")
        assert_error(submit(port, cookie, binding, amount="101", kind="withdrawal", key=2),
                     422, "insufficient_cash", "rolled_back")
        assert lookup(port, cookie, binding, key=2)[2]["status"] == "absent"
        assert revision(port, cookie) == funded["cash_revision"]
        assert submit(port, cookie, binding, amount="100.25", key=3)[0] == 200
        assert submit(port, cookie, binding, amount="200.5", kind="withdrawal", day="2026-01-07", key=4)[0] == 200
        assert summary(port, cookie)[2]["cash_balance"] == 0
        assert summary(port, cookie, cutoff="2026-01-06")[2]["cash_balance"] == 200.5
        assert summary(port, cookie, portfolio=2)[2] == untouched
        assert_error(summary(port, cookie, cutoff="2026-01-09"), 422, "future_cash_date", None)


def test_strict_input_session_context_and_utc(ledger, monkeypatch):
    from datetime import datetime, timezone
    from riskengine.db.cash_commands import cash_commands

    deposit, withdrawal = cash_commands(lambda: datetime(2028, 2, 29, 23, 59, tzinfo=timezone.utc))
    monkeypatch.setattr(cash_flows, "CASH_DEPOSIT", deposit)
    monkeypatch.setattr(cash_flows, "CASH_WITHDRAWAL", withdrawal)
    with serving(monkeypatch) as port:
        assert_error(availability(port, ""), 401, "session_required", None)
        cookie = issue_cookie(port)
        binding = availability(port, cookie)[2]["binding"]
        body = dict(binding, amount="0.125", kind="deposit", date="2028-02-29", operation_id=f"{1:032x}")
        for bad in ({"amount": True}, {"amount": 1}, {"amount": "1e3"}, {"amount": "0.1234567890123456"},
                    {"currency": "USD"}, {"source": "fixture"}, {"date": "2028-02-30"}, {"kind": "buy"}):
            response = call(port, cookie, BASE, "POST", body | bad)
            assert response[0] == 422 and response[2]["reason"] == "invalid_cash_input"
            assert set(response[2]) == {"reason", "attempt_outcome", "operation_status"}
        assert_error(call(port, cookie, BASE, "POST", body, Origin="http://example.invalid"),
                     403, "request_denied", "not_started")
        assert_error(call(port, cookie, BASE, "POST", body, **{"X-RiskEngine-Request": ""}),
                     403, "request_denied", "not_started")
        assert_error(submit(port, cookie, dict(binding, context="0"*64)), 409, "stale_context", "not_started")
        assert_error(submit(port, cookie, binding, day="2028-03-01"), 422, "future_cash_date", "rolled_back")
        assert call(port, cookie, BASE, "POST", body)[0] == 200


@pytest.mark.parametrize("mode", ["v1", "read_only", "legacy"])
def test_summary_remains_available_without_entry(tmp_path, monkeypatch, mode):
    root = tmp_path / mode
    path = create_v1(root) if mode == "v1" else lifecycle.create_database(root, schema=2)
    seed(path)
    monkeypatch.setenv("RISKENGINE_DB", str(path))
    monkeypatch.delenv("RISKENGINE_DEMO", raising=False)
    if mode == "read_only":
        monkeypatch.delenv("RISKENGINE_WRITE_DATA_ROOT", raising=False)
    else:
        monkeypatch.setenv("RISKENGINE_WRITE_DATA_ROOT", str(root))
    with closing(get_connection(path)) as db, db:
        db.execute("INSERT INTO cash_flows VALUES (1,1,'2026-01-05','DEPOSIT',100,'USD','fixture')")
    if mode == "legacy":
        monkeypatch.setenv("RISKENGINE_API_MODE", "legacy-read-only")
        code, _, raw = asgi_request(main.app, BASE + "/availability")
        assert code == 200 and json.loads(raw)["reason"] == "read_only"
        code, _, raw = asgi_request(main.app, BASE + "/summary?as_of=" + AS_OF)
        assert code == 200 and json.loads(raw)["cash_balance"] == 100
        code, _, raw = asgi_request(main.app, BASE, method="POST")
        assert code == 403 and json.loads(raw)["reason"] == "read_only"
        return
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        available = availability(port, cookie)[2]
        assert not available["available"] and available["binding"] is None
        assert available["reason"] == ("upgrade_required" if mode == "v1" else "read_only")
        assert summary(port, cookie)[2]["cash_balance"] == 100
        context = call(port, cookie)[2]["context"]
        response = submit(port, cookie, {"context": context, "database_id": "1"*32, "write_epoch": "2"*32})
        assert_error(response, 409 if mode == "v1" else 403,
                     "upgrade_required" if mode == "v1" else "read_only", "not_started")


def test_summary_trade_costs_and_existing_ledger_conflicts(ledger, monkeypatch):
    with closing(get_connection(ledger)) as db, db:
        db.execute("INSERT INTO cash_flows VALUES (1,1,'2026-01-05','DEPOSIT',100,'USD','fixture')")
        db.execute("INSERT INTO instruments(id,ticker,name,asset_type,currency) VALUES (1,'X','X','ETF','USD')")
        db.execute("""INSERT INTO transactions VALUES
          (1,1,1,'2026-01-07','BUY',4,20,'USD','fixture'),
          (2,1,1,'2026-01-08','SELL',1,25,'USD','fixture')""")
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        binding = availability(port, cookie)[2]["binding"]
        assert summary(port, cookie, cutoff="2026-01-07")[2]["cash_balance"] == 20
        current = summary(port, cookie)[2]
        assert current["cash_balance"] == 45 and current["net_external_contributions"] == 100
        assert_error(submit(port, cookie, binding, amount="30", day="2026-01-06", kind="withdrawal"),
                     422, "insufficient_cash", "rolled_back")
        with closing(get_connection(ledger)) as db, db:
            db.execute("UPDATE transactions SET currency='EUR' WHERE id=2")
        invalid = summary(port, cookie)[2]
        assert invalid["status"] == "unavailable" and invalid["reason"] == "currency_conflict"
        assert invalid["cash_balance"] is None and invalid["net_external_contributions"] is None
        assert_error(submit(port, cookie, binding), 422, "currency_conflict", "rolled_back")
        with closing(get_connection(ledger)) as db, db:
            db.execute("UPDATE transactions SET date='2026-02-30', currency='USD' WHERE id=2")
        assert summary(port, cookie)[2]["reason"] == "invalid_existing_ledger"


def test_pending_lookup_failed_replay_and_competing_withdrawals(ledger, monkeypatch):
    inside, release = Event(), Event()
    command = cash_flows.CASH_DEPOSIT

    def pause(select, parameters, baseline):
        command.validate_after(select, parameters, baseline)
        inside.set()
        assert release.wait(15)

    monkeypatch.setattr(cash_flows, "CASH_DEPOSIT", replace(command, validate_after=pause))
    with serving(monkeypatch) as port, ThreadPoolExecutor(2) as workers:
        cookie = issue_cookie(port)
        binding = availability(port, cookie)[2]["binding"]
        initial = revision(port, cookie)
        pending = workers.submit(submit, port, cookie, binding)
        try:
            assert inside.wait(10)
            assert lookup(port, cookie, binding)[2]["status"] == "absent"
            assert revision(port, cookie) == initial
            assert_error(submit(port, cookie, binding), 503, "lock_contention", "not_started")
            assert lookup(port, cookie, binding)[2]["status"] == "absent"
        finally:
            release.set()
        assert pending.result(timeout=10)[0] == 200
        results = list(workers.map(lambda key: submit(port, cookie, binding, amount="80",
                                                     kind="withdrawal", key=key), (2, 3)))
        assert sorted(r[0] for r in results) == [200, 422]
        assert summary(port, cookie)[2]["cash_balance"] == 20.25
        assert lookup(port, cookie, binding)[2]["status"] == "committed"


def test_restart_restore_and_replacement_fence_revision(ledger, monkeypatch, tmp_path):
    script = """
import json, os, sys, time
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from pytest import MonkeyPatch
from riskengine.db.connection import get_connection
from test_cash_flow_api import BASE, availability
from test_local_access import BROWSER_HOST, ORIGIN, serving, issue_cookie
with MonkeyPatch.context() as mp, serving(mp) as port:
    cookie = issue_cookie(port)
    binding = availability(port, cookie)[2]['binding']
    client = HTTPConnection("127.0.0.1", port, timeout=10)
    client.request("POST", BASE, json.dumps(dict(binding, amount="100.25", date="2026-01-05",
                   kind="deposit", operation_id=f"{1:032x}")),
                   {"Host": BROWSER_HOST, "Origin": ORIGIN, "Cookie": cookie,
                    "X-RiskEngine-Request": "1", "Content-Type": "application/json"})
    deadline = time.monotonic() + 10
    while True:
        with closing(get_connection(Path(os.environ["RISKENGINE_DB"]), read_only=True)) as db:
            if db.execute("SELECT COUNT(*) FROM operation_receipts").fetchone() == (1,):
                break
        assert time.monotonic() < deadline
        time.sleep(.05)
    os._exit(19)
"""
    initial = lifecycle.adopt_database(ledger, tmp_path / "replacement")
    backup = maintenance.create_backup(ledger.parent)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        original = availability(port, cookie)[2]["binding"]
        previous = revision(port, cookie)
    child = [sys.executable, "-B", "-c", script, str(Path(__file__).parent)]
    assert subprocess.run(child, env=os.environ.copy(), timeout=35).returncode == 19
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        renewed = availability(port, cookie)[2]["binding"]
        assert renewed["context"] != original["context"]
        assert {k: v for k, v in renewed.items() if k != "context"} == {k: v for k, v in original.items() if k != "context"}
        receipt = lookup(port, cookie, renewed)[2]
        assert receipt["status"] == "committed" and submit(port, cookie, renewed)[2] == receipt
    maintenance.restore_backup(backup, ledger.parent)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        restored = availability(port, cookie)[2]["binding"]
        assert revision(port, cookie) != previous
        assert_error(lookup(port, cookie, dict(renewed, context=restored["context"])),
                     409, "stale_context", "unknown")
    monkeypatch.setenv("RISKENGINE_DB", str(initial))
    monkeypatch.setenv("RISKENGINE_WRITE_DATA_ROOT", str(initial.parent))
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        assert revision(port, cookie) != previous


def test_report_snapshot_revision_and_rename(ledger, monkeypatch):
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
    inside, release = Event(), Event()
    original = main.get_report_response

    def pause(*args, **kwargs):
        report = original(*args, **kwargs)
        inside.set()
        assert release.wait(15)
        return report

    with serving(monkeypatch) as port, ThreadPoolExecutor(1) as worker:
        cookie = issue_cookie(port)
        binding = availability(port, cookie)[2]["binding"]
        assert submit(port, cookie, binding)[0] == 200
        before = revision(port, cookie)
        monkeypatch.setattr(main, "get_report_response", pause)
        pending = worker.submit(call, port, cookie, REPORT, **REV_HEADERS)
        try:
            assert inside.wait(10)
            assert submit(port, cookie, binding, amount="50", day="2026-01-07", key=2)[0] == 200
        finally:
            release.set()
        assert pending.result(timeout=10)[1]["x-riskengine-cash-revision"] == before
        old = pending.result()[1]["x-riskengine-report-revision"]
        monkeypatch.setattr(main, "get_report_response", original)
        expected = {"X-RiskEngine-Expected-Report-Revision": old}
        assert call(port, cookie, EXPORT, **expected)[2] == {"detail": {"reason": "report_revision_mismatch"}}
        preview = call(port, cookie, REPORT, **REV_HEADERS)
        assert preview[1]["x-riskengine-cash-revision"] == revision(port, cookie) != before
        expected = {"X-RiskEngine-Expected-Report-Revision": preview[1]["x-riskengine-report-revision"]}
        json_export = EXPORT.replace("format=markdown", "format=json")
        exported = call(port, cookie, json_export, **expected)
        assert exported[0] == 200 and exported[2] == preview[2]
        assert exported[1]["x-riskengine-report-revision"] == preview[1]["x-riskengine-report-revision"]
        with closing(HTTPConnection("127.0.0.1", port, timeout=8)) as client:
            client.request("GET", EXPORT, headers={"Host": BROWSER_HOST, "Cookie": cookie, **expected})
            response = client.getresponse()
            assert response.status == 200 and response.headers["Content-Type"].startswith("text/markdown")
            assert response.headers["X-RiskEngine-Report-Revision"] == preview[1]["x-riskengine-report-revision"]
            assert b"Cash" in response.read()
        assert "x-riskengine-report-revision" not in call(port, cookie, REPORT)[1]
        ticket = prepare(port, cookie, "Renamed cash", target=1)
        assert execute(port, cookie, ticket, "Renamed cash", target=1)[0] == 200
        assert revision(port, cookie) == preview[1]["x-riskengine-cash-revision"]
        assert call(port, cookie, EXPORT, **expected)[0] == 409


def test_hot_journal_returns_controlled_recovery_error(ledger, monkeypatch):
    with closing(get_connection(ledger)) as db, db:
        db.execute("UPDATE portfolios SET name=? WHERE id=1", ("a" * 1_000_000,))
    worker = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA cache_size=4')
db.execute('BEGIN IMMEDIATE')
db.execute('UPDATE portfolios SET name=? WHERE id=1', ('b' * 1_100_000,))
os._exit(19)
"""
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        binding = availability(port, cookie)[2]["binding"]
        assert subprocess.run([sys.executable, "-B", "-c", worker, str(ledger)], timeout=15).returncode == 19
        journal = ledger.with_name(ledger.name + "-journal")
        evidence = ledger.read_bytes(), journal.read_bytes()
        assert_error(availability(port, cookie), 503, "recovery_required", None)
        assert_error(submit(port, cookie, binding), 503, "recovery_required", "not_started")
        assert_error(lookup(port, cookie, binding), 503, "recovery_required", "unknown")
        assert (ledger.read_bytes(), journal.read_bytes()) == evidence
