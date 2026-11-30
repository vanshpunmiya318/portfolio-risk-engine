from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from riskengine.db import lifecycle, maintenance
from riskengine.db.application_writes import ApplicationWriteError, _validate_receipt_database
from riskengine.db.schema.loader import schema_sql, v3_catalog_statements


DATABASE_ID = b"d" * 16
ACTIVE_EPOCH = b"a" * 16
HISTORICAL_EPOCH = b"h" * 16
OPERATION_ID = b"o" * 16
FINGERPRINT = b"f" * 32
RECEIPT = (HISTORICAL_EPOCH, OPERATION_ID, FINGERPRINT, 1, "instrument_create", 2)
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def v3():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(schema_sql(3))
        db.execute("INSERT INTO database_metadata VALUES (1, ?, ?)", (DATABASE_ID, ACTIVE_EPOCH))
        yield db


def add_manual(db, identity=2, venue="XNAS", symbol="Abc.B", status="user_supplied"):
    key = symbol.upper()
    db.execute("INSERT INTO instruments VALUES (?, ?, 'Manual name', 'etf', 'USD', NULL, NULL, 'manual')",
               (identity, f"{venue}:{key}"))
    db.execute("INSERT INTO instrument_listings VALUES (?, ?, ?, ?, 'Listing evidence', ?, ?)",
               (identity, venue, symbol, key, status, "Verified evidence" if status == "verified" else None))


def map_provider(db, identity=2, key="listing-1"):
    db.execute("INSERT INTO instrument_provider_mappings VALUES (?, 'tiingo', ?, 'ABC.B', 'Mapping evidence')",
               (identity, key))


def test_exact_approved_catalog_ddl():
    proposal = (ROOT / "docs" / "instrument-catalog-v3-proposal.md").read_text(encoding="utf-8")
    expected = proposal.split("```sql\n", 1)[1].split("```", 1)[0].strip()
    expected = expected.replace("CREATE TABLE instruments (", 'CREATE TABLE "instruments" (', 1)
    assert "\n\n".join(statement.strip() for statement in v3_catalog_statements()) == expected


def test_empty_v3_and_existing_capability_boundaries(v3):
    assert lifecycle.DEFAULT_MANAGED_SCHEMA_VERSION == 2
    assert v3.execute("PRAGMA user_version").fetchone() == (3,)
    lifecycle.validate_v3_image(v3)
    assert maintenance._validate_managed(v3) == 3
    for validator in (lifecycle.schema_version, lifecycle.validate_structure, lifecycle._validate):
        with pytest.raises(lifecycle.DatabaseLifecycleError):
            validator(v3)
    with pytest.raises(ApplicationWriteError, match="incompatible_schema"):
        _validate_receipt_database(v3)  # The grant requires a persistent rollback-journal image.
    with pytest.raises(ValueError, match="Unsupported schema version"):
        schema_sql(4)


@pytest.mark.parametrize("version", [1, 2])
def test_existing_definitions_validate_in_original_scope(version):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(schema_sql(version))
        db.execute(f"PRAGMA user_version = {version}")
        if version == 2:
            db.execute("INSERT INTO database_metadata VALUES (1, ?, ?)", (DATABASE_ID, ACTIVE_EPOCH))
        assert lifecycle._validate(db) == version
        with pytest.raises(lifecycle.DatabaseLifecycleError, match="requires schema version 3"):
            lifecycle.validate_v3_image(db)


def test_catalog_and_financial_receipt_domains_and_inherited_values(v3):
    v3.execute("INSERT INTO instruments VALUES (1, ' Legacy ', '', ' Legacy ', 'eur', '', 'test', 'inherited_unknown')")
    add_manual(v3)
    add_manual(v3, 3, "XNYS", "ABC.B", "verified")
    map_provider(v3, 3)
    v3.execute("UPDATE instruments SET primary_source='tiingo' WHERE id=3")
    v3.execute("INSERT INTO portfolios VALUES (1, 'Existing', 'EUR')")
    v3.execute("INSERT INTO operation_receipts VALUES (?, ?, ?, 1, 'cash_deposit', 1, 10)", RECEIPT[:3])
    v3.execute("INSERT INTO instrument_catalog_receipts VALUES (?, ?, ?, ?, ?, ?)", RECEIPT)
    lifecycle.validate_v3_image(v3)
    assert v3.execute("SELECT ticker, name, asset_type, currency, sector, primary_source FROM instruments WHERE id=1").fetchone() == (
        " Legacy ", "", " Legacy ", "eur", "", "test",
    )
    assert v3.execute("SELECT ticker, primary_source FROM instruments WHERE id IN (2, 3) ORDER BY id").fetchall() == [
        ("XNAS:ABC.B", None), ("XNYS:ABC.B", "tiingo"),
    ]
    with pytest.raises(sqlite3.IntegrityError):
        v3.execute("INSERT INTO instrument_catalog_receipts VALUES (?, ?, ?, ?, ?, ?)", RECEIPT)
    v3.execute("DELETE FROM instrument_listings WHERE instrument_id=2")
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        v3.execute("DELETE FROM instruments WHERE id=2")


@pytest.mark.parametrize("statement", [
    "DROP TABLE instrument_catalog_receipts",
    "ALTER TABLE instruments ADD COLUMN extra TEXT",
    "CREATE INDEX unexpected ON instrument_catalog_receipts(instrument_id)",
    "DROP TRIGGER preserve_database_metadata",
    "PRAGMA user_version = 4",
])
def test_exact_schema_rejects_changes(v3, statement):
    v3.execute(statement)
    with pytest.raises(lifecycle.DatabaseLifecycleError):
        lifecycle.validate_v3_image(v3)


@pytest.mark.parametrize("old,new", [
    ("CHECK (fingerprint_version = 1)", "CHECK (fingerprint_version >= 1)"),
    ("REFERENCES instruments(id) ON DELETE RESTRICT", "REFERENCES portfolios(id) ON DELETE RESTRICT"),
    (") WITHOUT ROWID;", ");"),
])
def test_reject_changed_constraint_fk_and_storage(old, new):
    with closing(sqlite3.connect(":memory:")) as db:
        schema = schema_sql(3)
        body = v3_catalog_statements()[-1]
        assert old in body
        db.executescript(schema.replace(body, body.replace(old, new)))
        with pytest.raises(lifecycle.DatabaseLifecycleError, match="Incompatible database schema"):
            lifecycle.validate_v3_image(db)


@pytest.mark.parametrize("statement, message", [
    ("DELETE FROM instrument_listings WHERE instrument_id=2", "manual instrument"),
    ("UPDATE instruments SET asset_type='Legacy' WHERE id=2", "manual instrument"),
    ("UPDATE instruments SET currency='EUR' WHERE id=2", "manual instrument"),
    ("UPDATE instruments SET primary_source='tiingo' WHERE id=2", "provider assignment"),
    ("UPDATE instruments SET ticker='' WHERE id=2", "manual instrument"),
    ("UPDATE instruments SET name=X'4142' WHERE id=2", "manual instrument"),
    ("UPDATE instruments SET name=CAST(X'FF' AS TEXT) WHERE id=2", "could not be read"),
    ("UPDATE instruments SET name='a'||char(0)||'b' WHERE id=2", "manual instrument"),
    ("UPDATE instruments SET name='a'||char(127) WHERE id=2", "manual instrument"),
    ("UPDATE instrument_listings SET listing_reference='  ' WHERE instrument_id=2", "listing identity"),
    ("UPDATE instrument_listings SET listing_reference=X'41' WHERE instrument_id=2", "listing identity"),
    ("UPDATE instrument_listings SET listing_reference='a'||char(0) WHERE instrument_id=2", "listing identity"),
    ("UPDATE instrument_listings SET listing_reference='a'||char(0)||printf('%02049d', 0) WHERE instrument_id=2", "listing identity"),
    ("UPDATE instrument_listings SET display_symbol='A'||char(0), listing_symbol_key='A'||char(0) WHERE instrument_id=2", "listing identity"),
    ("UPDATE instrument_listings SET identity_status='verified', verification_reference=' ' WHERE instrument_id=2", "listing identity"),
    ("INSERT INTO instrument_provider_mappings VALUES (2,'tiingo','key','ABC','proof')", "provider mapping"),
    ("INSERT INTO instrument_catalog_receipts VALUES (randomblob(16),randomblob(16),zeroblob(32),1,'instrument_create',1)", "receipt effect"),
])
def test_image_rejects_invalid_catalog_data_that_fits_ddl(v3, statement, message):
    v3.execute("INSERT INTO instruments VALUES (1, 'OLD', 'Legacy', 'Old class', 'EUR', NULL, 'tiingo', 'inherited_unknown')")
    add_manual(v3)
    v3.execute(statement)
    with pytest.raises(lifecycle.DatabaseLifecycleError, match=message):
        lifecycle.validate_v3_image(v3)


@pytest.mark.parametrize("statement", [
    "UPDATE instruments SET primary_source='test' WHERE id=2",
    "UPDATE instrument_listings SET venue_mic='xnas' WHERE instrument_id=2",
    "UPDATE instrument_listings SET display_symbol='A B' WHERE instrument_id=2",
    "UPDATE instrument_listings SET display_symbol='É' WHERE instrument_id=2",
    "UPDATE instrument_listings SET listing_symbol_key='abc.b' WHERE instrument_id=2",
    "UPDATE instrument_listings SET listing_symbol_key=NULL WHERE instrument_id=2",
    "UPDATE instrument_listings SET listing_reference='' WHERE instrument_id=2",
    "UPDATE instrument_listings SET listing_reference=printf('%02049d', 0) WHERE instrument_id=2",
    "UPDATE instrument_listings SET verification_reference='supplied' WHERE instrument_id=2",
    "UPDATE instrument_listings SET identity_status='verified' WHERE instrument_id=2",
])
def test_ddl_rejects_invalid_fields(v3, statement):
    add_manual(v3)
    with pytest.raises(sqlite3.IntegrityError):
        v3.execute(statement)


def test_listing_and_provider_collisions(v3):
    add_manual(v3, status="verified")
    add_manual(v3, 3, "XNYS", "ABC.B", "verified")
    add_manual(v3, 4, "XNAS", "Different", "verified")
    with pytest.raises(sqlite3.IntegrityError):
        v3.execute("UPDATE instrument_listings SET display_symbol='aBC.B', listing_symbol_key='ABC.B' WHERE instrument_id=4")
    map_provider(v3)
    with pytest.raises(sqlite3.IntegrityError):
        map_provider(v3, 3)
    lifecycle.validate_v3_image(v3)


def test_invalid_mapping_evidence(v3):
    add_manual(v3, status="verified")
    map_provider(v3)
    v3.execute("UPDATE instrument_provider_mappings SET verification_reference=char(9)")
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="provider mapping"):
        lifecycle.validate_v3_image(v3)


@pytest.mark.parametrize("column,value", [
    (0, b"short"), (0, bytes(16)), (0, "a" * 16),
    (1, b"short"), (1, bytes(16)), (1, "o" * 16), (1, None),
    (2, b"short"), (2, "f" * 32), (3, 2), (3, "one"),
    (4, "cash_deposit"), (5, 0), (5, 3),
])
def test_catalog_receipt_ddl_rejects_invalid_values(v3, column, value):
    add_manual(v3)
    values = list(RECEIPT)
    values[column] = value
    with pytest.raises(sqlite3.IntegrityError):
        v3.execute("INSERT INTO instrument_catalog_receipts VALUES (?, ?, ?, ?, ?, ?)", values)


def test_check_constraint_bypass_cannot_validate(v3):
    add_manual(v3)
    v3.execute("PRAGMA ignore_check_constraints=ON")
    v3.execute("INSERT INTO instrument_catalog_receipts VALUES (?, ?, ?, ?, ?, ?)", (*RECEIPT[:3], 2, *RECEIPT[4:]))
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="CHECK constraints enabled"):
        lifecycle.validate_v3_image(v3)
    v3.execute("PRAGMA ignore_check_constraints=OFF")
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="integrity check failed"):
        lifecycle.validate_v3_image(v3)


def test_image_checks_receipt_foreign_keys_even_when_the_connection_disabled_them(v3):
    v3.commit()
    v3.execute("PRAGMA foreign_keys=OFF")
    v3.execute("INSERT INTO instrument_catalog_receipts VALUES (?, ?, ?, ?, ?, ?)", RECEIPT)
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="foreign-key violations"):
        lifecycle.validate_v3_image(v3)


def test_isolated_parent_rebuild_preserves_dependent_schema_and_records():
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript(schema_sql(2) + "PRAGMA user_version=2;")
        with db:
            db.execute("INSERT INTO database_metadata VALUES (1, ?, ?)", (DATABASE_ID, ACTIVE_EPOCH))
            db.execute("INSERT INTO instruments VALUES (41, ' Existing ', 'Name', ' Class ', 'EUR', NULL, 'test')")
            db.execute("INSERT INTO portfolios VALUES (1, 'Existing', 'EUR')")
            db.execute("INSERT INTO transactions VALUES (1,1,41,'2026-01-05','BUY',1,3,'EUR','test')")
            db.execute("INSERT INTO cash_flows VALUES (21,1,'2026-01-05','DEPOSIT',10,'EUR','test')")
            db.execute("INSERT INTO prices VALUES (1,41,'2026-01-05',3,3,3,3,3,1,'test','test')")
            db.execute("INSERT INTO corporate_actions VALUES (1,41,'2026-01-06','SPLIT',2,'test','test')")
            db.execute("INSERT INTO corporate_action_coverage VALUES (1,41,'2026-01-05','2026-01-06','tiingo','test')")
            db.execute("INSERT INTO operation_receipts VALUES (?, ?, ?, 1, 'cash_deposit', 1, 21)", RECEIPT[:3])
        assert lifecycle._validate(db) == 2
        dependent = ("portfolios", "transactions", "cash_flows", "prices", "corporate_actions",
                     "corporate_action_coverage", "operation_receipts", "database_metadata")

        def snapshot():
            return {table: (db.execute(f"SELECT * FROM {table}").fetchall(),
                            db.execute(f"PRAGMA foreign_key_list({table})").fetchall(),
                            db.execute("SELECT sql FROM sqlite_schema WHERE name=?", (table,)).fetchone())
                    for table in dependent}

        before = snapshot()
        original = db.execute("SELECT * FROM instruments").fetchall()
        parent, *catalog = v3_catalog_statements()
        db.execute("PRAGMA foreign_keys=OFF")
        assert db.execute("PRAGMA foreign_keys").fetchone() == (0,)
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(parent.replace('CREATE TABLE "instruments"', 'CREATE TABLE "instruments_v3"', 1))
            db.execute("""
                INSERT INTO instruments_v3(id, ticker, name, asset_type, currency, sector, primary_source, catalog_origin)
                SELECT id, ticker, name, asset_type, currency, sector, primary_source, 'inherited_unknown' FROM instruments
            """)
            db.execute("DROP TABLE instruments")
            db.execute("ALTER TABLE instruments_v3 RENAME TO instruments")
            for statement in catalog:
                db.execute(statement)
            db.execute("PRAGMA user_version=3")
        db.execute("PRAGMA foreign_keys=ON")
        assert db.execute("PRAGMA foreign_keys").fetchone() == (1,)
        lifecycle.validate_v3_image(db)
        assert snapshot() == before
        assert db.execute("SELECT * FROM instruments").fetchall() == [(*row, "inherited_unknown") for row in original]
        assert lifecycle.read_database_metadata(db) == lifecycle.DatabaseMetadata(DATABASE_ID, ACTIVE_EPOCH)
