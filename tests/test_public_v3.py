"""Public compatibility tests against disposable databases and the production API."""

from contextlib import closing
from pathlib import Path
import subprocess
import sys
from types import ModuleType

import pytest

from riskengine.db import lifecycle, maintenance
from riskengine.db.application_transactions import TransactionError, TransactionExecutor
from riskengine.db.application_writes import ApplicationWrites
from riskengine.db.connection import get_connection
from riskengine.db.maintenance_lock import pending_path
from test_benchmark import golden_spy_db
from test_cash_flow_api import BASE, EXPORT, REPORT, REV_HEADERS, assert_error, availability, lookup, submit, summary
from test_database_maintenance_v3 import managed_fixture
from test_golden_portfolio import golden_db
from test_local_access import issue_cookie, serving
from test_portfolio_management import OPERATIONS, call, execute, prepare
from test_portfolio_management_parity import snapshot


def select(path, monkeypatch, *, writable=True):
    monkeypatch.setenv("RISKENGINE_DB", str(path))
    monkeypatch.delenv("RISKENGINE_DEMO", raising=False)
    if writable:
        monkeypatch.setenv("RISKENGINE_WRITE_DATA_ROOT", str(path.parent))
    else:
        monkeypatch.delenv("RISKENGINE_WRITE_DATA_ROOT", raising=False)


def records(path, tables):
    with closing(get_connection(path, read_only=True)) as db:
        return [db.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall() for table in tables]


def test_fresh_default_v3_public_workflow(tmp_path, monkeypatch):
    path = lifecycle.create_database(tmp_path / "fresh")
    assert lifecycle.inspect_database(path) == 3
    select(path, monkeypatch)
    with serving(monkeypatch) as port:
        assert call(port, "", "/api/portfolios")[0] == 401
        cookie = issue_cookie(port)
        assert call(port, cookie, "/ready")[0] == 200
        assert call(port, cookie)[2]["portfolios"] == []
        for name, currency in (("Fresh USD", "USD"), ("Fresh EUR", "EUR")):
            ticket = prepare(port, cookie, name, currency=currency)
            assert execute(port, cookie, ticket, name, currency=currency)[2]["outcome"] == "committed"
        ticket = prepare(port, cookie, "Renamed USD", target=1)
        assert execute(port, cookie, ticket, "Renamed USD", target=1)[2]["portfolio"]["name"] == "Renamed USD"
        binding = availability(port, cookie)[2]["binding"]
        for kind, amount, key in (("deposit", "100", 51), ("withdrawal", "25", 52)):
            result = submit(port, cookie, binding, kind=kind, amount=amount, key=key)
            assert result[0] == 200
            assert lookup(port, cookie, binding, key=key)[2] == result[2]
            assert submit(port, cookie, binding, kind=kind, amount=amount, key=key)[2] == result[2]
        totals = summary(port, cookie)[2]
        assert totals["cash_balance"] == totals["net_external_contributions"] == 75
        history = call(port, cookie, "/api/portfolios/1/transactions")[2]
        assert len(history["external_cash_flows"]) == 2
        assert history["trades"] == []
        assert call(port, cookie, "/api/instruments")[2]["instruments"] == []
        assert call(port, cookie, "/api/instruments", "POST", {})[2]["reason"] == "invalid_binding"
        assert call(port, cookie, "/api/portfolios/1/transactions", "POST", {})[0] == 405
        report = call(port, cookie, REPORT, **REV_HEADERS)
        assert report[0] == 200
        assert report[2]["status"] == "partial"
    before = path.read_bytes()
    select(path, monkeypatch, writable=False)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        assert not availability(port, cookie)[2]["available"]
        assert summary(port, cookie)[2]["cash_balance"] == 75
        assert call(port, cookie, "/api/instruments")[2]["instruments"] == []
    assert path.read_bytes() == before


def test_migrated_production_receipts_and_v3_commands(tmp_path, monkeypatch):
    path = lifecycle.create_database(tmp_path / "active", schema=2)
    assert lifecycle.inspect_database(path) == 2
    select(path, monkeypatch)
    commands = [dict(key=11, amount="100", kind="deposit"), dict(key=12, amount="25", kind="withdrawal")]
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        ticket = prepare(port, cookie, "Before")
        assert execute(port, cookie, ticket, "Before")[2]["outcome"] == "committed"
        original = availability(port, cookie)[2]["binding"]
        outcomes = [submit(port, cookie, original, **command) for command in commands]
        assert all(result[0] == 200 for result in outcomes)
        assert summary(port, cookie)[2]["cash_balance"] == 75
        report = call(port, cookie, REPORT, **REV_HEADERS)
        assert report[0] == 200
    tables = ("cash_flows", "operation_receipts")
    initial = records(path, tables)
    assert len(initial[0]) == len(initial[1]) == 2
    lifecycle_before = maintenance._offline_metadata(path)
    maintenance.migrate_database(path.parent, to_version=3)
    assert maintenance._offline_metadata(path) == lifecycle_before
    assert records(path, tables) == initial
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        assert call(port, cookie, "/ready")[0] == 200
        assert call(port, cookie, "/api/instruments")[2]["instruments"] == []
        current = availability(port, cookie)[2]["binding"]
        assert current != original and current == (original | {"context": current["context"]})
        for command, result in zip(commands, outcomes, strict=True):
            assert lookup(port, cookie, current, key=command["key"])[2] == result[2]
            assert submit(port, cookie, current, **command)[2] == result[2]
        assert_error(submit(port, cookie, current, **(commands[0] | {"amount": "99"})),
                     409, "operation_conflict", "rolled_back")
        assert records(path, tables) == initial
        assert call(port, cookie, EXPORT, **{"X-RiskEngine-Database-Context": original["context"]})[0] == 409
        ticket = prepare(port, cookie, "After", target=1)
        renamed = execute(port, cookie, ticket, "After", target=1)[2]["portfolio"]
        assert renamed == {"id": 1, "name": "After", "currency": "USD"}
        assert call(port, cookie)[2]["portfolios"] == [renamed]
        ticket = prepare(port, cookie, "Euro", currency="EUR")
        assert execute(port, cookie, ticket, "Euro", currency="EUR")[2]["outcome"] == "committed"
        assert lookup(port, cookie, current, key=11, base=BASE.replace("/1/", "/2/"))[2]["status"] == "absent"
        assert submit(port, cookie, current, amount="10", key=13)[0] == 200
        assert submit(port, cookie, current, amount="5", kind="withdrawal", key=14)[0] == 200
        assert summary(port, cookie)[2]["cash_balance"] == 80


def test_catalog_and_read_only_v3(tmp_path, monkeypatch):
    path = managed_fixture(tmp_path / "catalog", 3)
    with closing(get_connection(path)) as db, db:
        db.execute("INSERT INTO instruments VALUES (100,'XNYS:ABC','Other','etf','USD',NULL,NULL,'manual')")
        db.execute("INSERT INTO instrument_listings VALUES (100,'XNYS','ABC','ABC','Local','user_supplied',NULL)")
    before = path.read_bytes()
    select(path, monkeypatch, writable=False)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        assert call(port, cookie, "/ready")[0] == 200
        assert not availability(port, cookie)[2]["available"]
        directory = call(port, cookie)[2]
        assert call(port, cookie, OPERATIONS, "POST", {
            "context": directory["context"], "name": "Denied", "currency": "USD", "target": None,
        })[0] == 403
        page = call(port, cookie, "/api/instruments?q=ABC&limit=1")[2]
        first, = page["instruments"]
        assert first["id"] == "99"
        assert (first["ticker"], first["display_symbol"], first["venue_mic"]) == ("XNAS:ABC", "ABC", "XNAS")
        assert (first["catalog_origin"], first["listing_identity"], first["primary_source"]) == (
            "manual", "stored_verified", "tiingo")
        second, = call(port, cookie, "/api/instruments?q=ABC&limit=1&cursor=" + page["next_cursor"])[2]["instruments"]
        assert second["id"] == "100" and second["venue_mic"] == "XNYS"
        assert second["primary_source"] is None and second["listing_identity"] == "user_supplied"
        assert call(port, cookie, "/api/instruments/100")[2]["instrument"] == second
        inherited = call(port, cookie, "/api/instruments/7")[2]["instrument"]
        assert inherited["catalog_origin"] == "inherited_unknown" and inherited["display_symbol"] is None
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        assert call(port, cookie, "/api/instruments?q=ABC&limit=1&cursor=" + page["next_cursor"])[0] == 409
    assert path.read_bytes() == before


@pytest.mark.parametrize("damage", ["schema", "catalog", "future", "sidecar"])
def test_public_admission_fails_closed(tmp_path, monkeypatch, damage):
    path = managed_fixture(tmp_path / "active", 3)
    with closing(get_connection(path)) as db, db:
        if damage == "schema":
            db.execute("CREATE TABLE unexpected(id)")
        elif damage == "catalog":
            db.execute("DELETE FROM instrument_provider_mappings")
        elif damage == "future":
            db.execute("PRAGMA user_version=4")
    if damage == "sidecar":
        path.with_name(path.name + "-journal").touch()
    select(path, monkeypatch)
    before = path.read_bytes()
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        for route in ("/ready", "/api/portfolios", "/api/instruments", BASE + "/availability"):
            status, _, body = call(port, cookie, route)
            assert status == 503 and str(path) not in str(body)
    assert path.read_bytes() == before


def test_v3_fresh_validated_once_then_replacement_and_marker(tmp_path, monkeypatch):
    from riskengine.api import main

    path = lifecycle.create_database(tmp_path / "active", schema=3)
    select(path, monkeypatch)
    real_validate = main.validate_v3_image
    admissions = []

    def track(connection):
        admissions.append(connection)
        real_validate(connection)

    monkeypatch.setattr(main, "validate_v3_image", track)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        assert call(port, cookie, "/ready")[0] == 200
        assert call(port, cookie)[2]["portfolios"] == []
        assert call(port, cookie, "/api/instruments")[2]["instruments"] == []
        assert len(admissions) == 1
        ticket = prepare(port, cookie, "Original")
        context = call(port, cookie)[2]["context"]
        replacement = lifecycle.create_database(tmp_path / "replacement", schema=3)
        replacement.replace(path)
        assert call(port, cookie, "/api/portfolios/1/holdings",
                    **{"X-RiskEngine-Database-Context": context})[0] == 409
        assert execute(port, cookie, ticket, "Original")[0] == 409
        assert call(port, cookie, "/ready")[0] == 200
        assert len(admissions) == 2
        directory = call(port, cookie)[2]
        assert directory["portfolios"] == []
        current = directory["context"]
        pending_path(path).write_text("{}", encoding="ascii")
        assert call(port, cookie, "/ready")[0] == 503
        assert call(port, cookie, OPERATIONS, "POST", {
            "context": current,
            "name": "Denied", "currency": "USD", "target": None,
        })[0] == 503


@pytest.mark.parametrize("source_version,adopt", [(3, False), (2, False), (1, False), (3, True), (2, True)])
def test_public_restore_and_adoption_fence_logical_operations(tmp_path, monkeypatch, source_version, adopt):
    source = managed_fixture(tmp_path / "source", source_version)
    select(source, monkeypatch)
    binding = None
    if source_version in (2, 3):
        with serving(monkeypatch) as port:
            cookie = issue_cookie(port)
            binding = availability(port, cookie)[2]["binding"]
            assert submit(port, cookie, binding, key=23)[0] == 200
            assert lookup(port, cookie, binding, key=int.from_bytes(b"o" * 16))[2]["status"] == "absent"
        if source_version == 3:
            with closing(get_connection(source)) as db, db:
                db.execute("UPDATE instrument_catalog_receipts SET write_epoch=?",
                           (bytes.fromhex(binding["write_epoch"]),))
            with serving(monkeypatch) as port:
                cookie = issue_cookie(port)
                renewed = availability(port, cookie)[2]["binding"]
                assert lookup(port, cookie, renewed, key=int.from_bytes(b"o" * 16))[2]["status"] == "absent"
                assert lookup(port, cookie, renewed, key=int.from_bytes(b"o" * 16),
                              base=BASE.replace("/1/", "/2/"))[2]["cash_flow_id"] == "21"
    root = tmp_path / "target"
    displaced = None
    if adopt:
        target = lifecycle.adopt_database(source, root, schema=3)
    else:
        target = managed_fixture(root, 3)
        select(target, monkeypatch)
        with serving(monkeypatch) as port:
            displaced = availability(port, issue_cookie(port))[2]["binding"]
        maintenance.restore_backup(maintenance.create_backup(source.parent), root, upgrade_to_v3=source_version != 3)
    tables = ["cash_flows"]
    if source_version >= 2:
        tables.append("operation_receipts")
    if source_version == 3:
        tables.append("instrument_catalog_receipts")
    preserved = records(source, tables)
    assert records(target, tables) == preserved
    select(target, monkeypatch)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        current = availability(port, cookie)[2]["binding"]
        if binding:
            assert (current["database_id"] == binding["database_id"]) is (not adopt)
            assert current["write_epoch"] != binding["write_epoch"]
        for prior in filter(None, (binding, displaced)):
            stale = prior | {"context": current["context"]}
            assert_error(lookup(port, cookie, stale, key=23), 409, "stale_context", "unknown")
            assert_error(submit(port, cookie, stale, key=23), 409, "stale_context", "rolled_back")
        assert lookup(port, cookie, current, key=23)[2]["status"] == "absent"
        assert lookup(port, cookie, current, key=int.from_bytes(b"o" * 16))[2]["status"] == "absent"
    assert records(target, tables) == preserved


def test_v3_grant_sql_boundaries(tmp_path):
    path = managed_fixture(tmp_path / "active", 3)
    executor = TransactionExecutor(ApplicationWrites(path, "override", protected=True, data_root=str(path.parent)))
    writes = executor._writes
    identity = writes._identity(path)
    before = path.read_bytes()
    for table in ("instruments", "instrument_listings", "instrument_provider_mappings", "instrument_catalog_receipts",
                  "transactions", "prices", "corporate_actions", "corporate_action_coverage", "cash_flows"):
        for grant in (
            lambda operation: executor.run_portfolio(operation, expected_identity=identity),
            lambda operation: executor._run_granted(operation, lambda: writes._connect_receipts(identity),
                                                     receipt_only=True),
        ):
            with pytest.raises(TransactionError, match="forbidden_sql") as denied:
                grant(lambda tx: tx.execute(f"DELETE FROM {table}"))
            assert denied.value.outcome == "rolled_back"
    with pytest.raises(TransactionError, match="forbidden_sql"):
        executor._run_granted(
            lambda tx: tx._insert_receipted_effect(
                "transactions",
                "INSERT INTO transactions VALUES (19,1,7,'2026-01-05','BUY',1,1,'USD','test') RETURNING id", (),
            ),
            lambda: writes._connect_receipts(identity),
            receipt_only=True,
        )
    assert path.read_bytes() == before


def test_v2_to_v3_financial_parity(golden_spy_db, tmp_path, monkeypatch):
    from riskengine.api import main

    source, _ = golden_spy_db
    with source:
        source.execute("INSERT INTO portfolios VALUES (2, 'Second', 'USD')")
        source.execute("INSERT INTO cash_flows VALUES (300, 2, '2026-01-05', 'DEPOSIT', 222,'USD','parity')")
    root = tmp_path / "active"
    path = lifecycle.adopt_database(Path(source.execute("PRAGMA database_list").fetchone()[2]), root)
    select(path, monkeypatch)
    published = ModuleType("published_phase27_checkpoint")
    published.__file__ = main.__file__
    reference = subprocess.check_output(
        ["git", "show", "0eaf960e98e9a4f70aaf014c7a43924da0f2a687:src/riskengine/api/main.py"], cwd=main.ROOT,
    )
    with monkeypatch.context() as isolated:
        isolated.setitem(sys.modules, published.__name__, published)
        exec(compile(reference, main.__file__, "exec"), published.__dict__)
        isolated.setattr(main, "app", published.app)
        with serving(monkeypatch) as port:
            expected = snapshot(port, issue_cookie(port))
    with serving(monkeypatch) as port:
        before = snapshot(port, issue_cookie(port))
    assert before == expected
    assert all(status == 200 for status, _, _ in before.values())
    maintenance.migrate_database(root, to_version=3)
    with serving(monkeypatch) as port:
        assert snapshot(port, issue_cookie(port)) == before
