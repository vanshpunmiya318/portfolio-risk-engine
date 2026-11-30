from contextlib import closing
import sqlite3

import pytest

from managed_fixtures import adopt_v1, create_v1

from riskengine.api import main
from riskengine.db import lifecycle, maintenance
from riskengine.db.application_writes import ApplicationWriteError, ApplicationWrites
from riskengine.db.connection import get_connection
from riskengine.db.schema.loader import create_schema, schema_sql
from test_api_cache_policy import request
from test_benchmark import golden_spy_db
from test_golden_portfolio import golden_db


@pytest.fixture
def staged(tmp_path):
    path = tmp_path / "staged.db"
    create_schema(path)
    return path


@pytest.fixture
def v2(staged):
    with closing(get_connection(staged)) as db:
        lifecycle._prepare_v2_staged_image(db)
        with db:
            db.execute("INSERT INTO portfolios VALUES (1, 'First', 'USD'), (2, 'Second', 'USD')")
        yield db


def test_legacy_schema_is_preserved_with_v2_defaults(staged, tmp_path):
    assert schema_sql(0) == schema_sql(1)
    assert lifecycle.inspect_database(staged) == 0
    adopted = lifecycle.adopt_database(staged, tmp_path / "adopted")
    assert lifecycle.inspect_database(adopted) == 2
    assert lifecycle.inspect_database(staged) == 0
    created = lifecycle.create_database(tmp_path / "created", schema=2)
    assert lifecycle.inspect_database(created) == 2
    second = lifecycle.create_database(tmp_path / "second", schema=2)
    with closing(get_connection(created, read_only=True)) as first, closing(get_connection(second, read_only=True)) as other:
        first_metadata = lifecycle.read_database_metadata(first)
        second_metadata = lifecycle.read_database_metadata(other)
        assert first_metadata.database_id != second_metadata.database_id
        assert first_metadata.active_write_epoch != second_metadata.active_write_epoch
        assert first.execute("SELECT count(*) FROM operation_receipts").fetchone() == (0,)


def test_adopt_v1_preserves_source_and_upgrades_copy(tmp_path):
    source = create_v1(tmp_path / "v1")
    with closing(get_connection(source)) as db, db:
        db.execute("INSERT INTO portfolios VALUES (12, 'Original', 'EUR')")
        db.execute("INSERT INTO cash_flows VALUES (34, 12, '2025-01-02', 'DEPOSIT', 23, 'EUR', 'fixture')")
    original_bytes = source.read_bytes()
    adopted = lifecycle.adopt_database(source, tmp_path / "adopted-from-v1")
    assert source.read_bytes() == original_bytes
    assert lifecycle.inspect_database(source) == 1
    assert lifecycle.inspect_database(adopted) == 2
    with closing(get_connection(adopted, read_only=True)) as db:
        assert db.execute("SELECT * FROM portfolios").fetchall() == [(12, "Original", "EUR")]
        assert db.execute("SELECT * FROM cash_flows").fetchall() == [
            (34, 12, "2025-01-02", "DEPOSIT", 23, "EUR", "fixture"),
        ]


@pytest.mark.parametrize(("version", "message"), [(2, "Incompatible database schema"), (17, "Unsupported schema version")])
def test_reject_wrong_declarations(staged, version, message):
    with closing(get_connection(staged)) as db:
        db.execute(f"PRAGMA user_version = {version}")
        with pytest.raises(lifecycle.DatabaseLifecycleError, match=message):
            lifecycle._validate(db)


def test_valid_v2_staged_image_and_activation_boundaries(staged, tmp_path):
    with closing(get_connection(staged)) as db:
        assert lifecycle._prepare_v2_staged_image(db) == lifecycle.read_database_metadata(db)
        assert maintenance._validate_managed(db) == 2
    assert lifecycle.inspect_database(staged) == 2
    adopted = lifecycle.adopt_database(staged, tmp_path / "adopted")
    assert lifecycle.inspect_database(adopted) == 2


def test_wrong_legacy_declaration_and_extra_schema_objects(v2):
    v2.execute("PRAGMA user_version = 1")
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="Incompatible database schema"):
        lifecycle._validate(v2)
    v2.execute("PRAGMA user_version = 2")
    v2.execute("CREATE INDEX unexpected ON operation_receipts(effect_id)")
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="index unexpected"):
        lifecycle._validate(v2)


def test_singleton_duplicate_deletion_and_corruption(v2):
    with pytest.raises(sqlite3.IntegrityError):
        v2.execute("INSERT INTO database_metadata SELECT * FROM database_metadata")
    with pytest.raises(sqlite3.IntegrityError):
        v2.execute("INSERT INTO database_metadata SELECT 2, database_id, active_write_epoch FROM database_metadata")
    with pytest.raises(sqlite3.IntegrityError, match="cannot be deleted"):
        v2.execute("DELETE FROM database_metadata")
    v2.execute("PRAGMA ignore_check_constraints = ON")
    v2.execute("UPDATE database_metadata SET active_write_epoch = database_id")
    v2.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="must be distinct"):
        lifecycle._validate(v2)


def test_reject_unseeded_v2_metadata():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(schema_sql(2))
        db.execute("PRAGMA user_version = 2")
        with pytest.raises(lifecycle.DatabaseLifecycleError, match="exactly one"):
            lifecycle._validate(db)


@pytest.mark.parametrize("value", [b"", bytes(16), "a" * 16, bytes(17), None])
@pytest.mark.parametrize("column", ["database_id", "active_write_epoch"])
def test_invalid_metadata_tokens(v2, column, value):
    with pytest.raises(sqlite3.IntegrityError):
        v2.execute(f"UPDATE database_metadata SET {column} = ?", (value,))


def test_epoch_generation_does_not_write_staged_metadata(v2):
    original = lifecycle.read_database_metadata(v2)
    next_epoch = original.next_epoch()
    clone = lifecycle.DatabaseMetadata.generate()
    assert next_epoch.database_id == original.database_id
    assert next_epoch.active_write_epoch != original.active_write_epoch
    assert clone.database_id != original.database_id
    assert clone.active_write_epoch != original.active_write_epoch
    assert lifecycle.read_database_metadata(v2) == original


RECEIPT_SQL = "INSERT INTO operation_receipts VALUES (?, ?, ?, ?, ?, ?, ?)"


@pytest.mark.parametrize(("index", "value"), [
    (0, bytes(16)), (1, "x" * 16), (2, b"short"), (3, 2),
    (4, "BUY"), (4, "trade\x00extra"), (4, "trade-"), (5, 99), (6, 0), (6, 1.5),
])
def test_reject_invalid_receipts(v2, index, value):
    metadata = lifecycle.read_database_metadata(v2)
    args = [metadata.active_write_epoch, b"o" * 16, b"f" * 32, 1, "buy", 1, 1]
    args[index] = value
    with pytest.raises(sqlite3.IntegrityError):
        v2.execute(RECEIPT_SQL, args)


def test_receipts_unique_across_commands_and_portfolios_but_distinct_epochs(v2):
    metadata = lifecycle.read_database_metadata(v2)
    args = (metadata.active_write_epoch, b"o" * 16, b"f" * 32, 1, "buy", 1, 1)
    v2.execute(RECEIPT_SQL, args)
    with pytest.raises(sqlite3.IntegrityError):
        v2.execute(RECEIPT_SQL, (*args[:4], "sell", 2, 1))
    with pytest.raises(sqlite3.IntegrityError):
        v2.execute("DELETE FROM portfolios WHERE id = 1")
    v2.execute(RECEIPT_SQL, (metadata.next_epoch().active_write_epoch, *args[1:]))
    assert lifecycle._validate(v2) == 2


def test_validation_rejects_preexisting_corrupt_receipt(v2):
    metadata = lifecycle.read_database_metadata(v2)
    v2.execute("PRAGMA ignore_check_constraints = ON")
    v2.execute(RECEIPT_SQL, (metadata.active_write_epoch, b"o" * 16, b"short", 1, "buy", 1, 1))
    v2.execute("PRAGMA ignore_check_constraints = OFF")
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="integrity check failed"):
        lifecycle._validate(v2)


def test_validation_checks_receipt_foreign_keys_even_if_insertion_did_not(v2):
    v2.execute("PRAGMA foreign_keys = OFF")
    metadata = lifecycle.read_database_metadata(v2)
    v2.execute(RECEIPT_SQL, (metadata.active_write_epoch, b"o" * 16, b"f" * 32, 1, "buy", 99, 1))
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="foreign-key violations"):
        lifecycle._validate(v2)


def test_stage_preparation_rolls_back_ddl_and_version_on_failure(staged, monkeypatch):
    with closing(get_connection(staged)) as db:
        monkeypatch.setattr(lifecycle, "v2_schema_statements", lambda: (
            "CREATE TABLE first_statement(id INTEGER)", "invalid SQL",
        ))
        with pytest.raises(sqlite3.OperationalError):
            lifecycle._prepare_v2_staged_image(db)
        assert lifecycle._validate(db) == 0
        assert not db.in_transaction


def test_migration_and_restore_preserve_financial_data_and_read_contract(golden_spy_db, tmp_path, monkeypatch):
    source, portfolio_id = golden_spy_db
    assert portfolio_id == 1
    path = adopt_v1(source.execute("PRAGMA database_list").fetchone()[2], tmp_path / "managed")
    monkeypatch.setenv("RISKENGINE_DB", str(path))
    monkeypatch.delenv("RISKENGINE_DEMO", raising=False)
    target = "/api/portfolios/1"
    variants = ["/api/portfolio/summary", *(target + suffix for suffix in (
        "/summary", "/holdings", "/transactions", "/performance", "/risk", "/allocation",
        "/report", "/report/export?format=json", "/report/export?format=markdown",
    ))]
    expected = [request(main.app, variant) for variant in variants]
    assert all(status == 200 for status, _, _ in expected)
    tables = ("portfolios", "instruments", "transactions", "cash_flows", "prices",
              "corporate_actions", "corporate_action_coverage")

    def rows(database=path):
        with closing(get_connection(database, read_only=True)) as db:
            return [db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall() for table in tables]

    before = rows()
    v1_backup = maintenance.create_backup(path.parent)
    maintenance.migrate_database(path.parent)
    assert rows() == before
    assert [request(main.app, variant) for variant in variants] == expected
    v2_backup = maintenance.create_backup(path.parent)
    for bundle in (v1_backup, v2_backup):
        maintenance.restore_backup(bundle, path.parent)
        assert rows() == before
        assert [request(main.app, variant) for variant in variants] == expected
    adopted = lifecycle.adopt_database(path, tmp_path / "adopted-v2")
    provisioned = lifecycle.create_database(tmp_path / "new-v2", schema=2)
    with closing(get_connection(provisioned)) as db, db:
        for table, records in zip(tables, before, strict=True):
            if records:
                placeholders = ", ".join("?" for _ in records[0])
                db.executemany(f"INSERT INTO {table} VALUES ({placeholders})", records)
    for candidate in (adopted, provisioned):
        assert rows(candidate) == before
        monkeypatch.setenv("RISKENGINE_DB", str(candidate))
        assert [request(main.app, variant) for variant in variants] == expected
    writes = ApplicationWrites(path, "override", protected=True, data_root=str(path.parent))
    with pytest.raises(ApplicationWriteError) as blocked:
        with writes.connect():
            pytest.fail("v2 must not open for application writes")
    assert blocked.value.reason == "schema_version"
