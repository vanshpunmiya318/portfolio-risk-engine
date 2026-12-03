from contextlib import closing
import hashlib
import shutil
import sqlite3
from struct import pack

import pytest

from riskengine.api import main
from riskengine.db import lifecycle, maintenance, private_v4
from riskengine.db.application_writes import ApplicationWriteError, ApplicationWrites
from riskengine.db.connection import get_connection
from riskengine.db.legacy_writes import require_legacy_write
from riskengine.db.schema.loader import schema_sql
from riskengine.db.transactions import get_cost_basis, get_positions


ERROR = lifecycle.DatabaseLifecycleError
TABLES = (
    "corporate_action_projection_versions", "corporate_action_legacy_members",
    "corporate_action_projection_heads", "corporate_action_active_bindings",
)


def digest(path):
    return hashlib.sha256(path.read_bytes()).digest()


@pytest.fixture
def v3(tmp_path):
    source = tmp_path / "source.db"
    with closing(get_connection(source)) as db, db:
        db.executescript(schema_sql(3))
        db.execute("INSERT INTO database_metadata VALUES (1, ?, ?)", (b'd' * 16, b'e' * 16))
    return source


def populate(source, actions):
    with closing(get_connection(source)) as db, db:
        db.executemany("INSERT INTO instruments VALUES (?,?,'Asset','etf','USD',NULL,NULL,?)",
                       ((1, 'XLE', 'inherited_unknown'), (2, 'XNAS:ABC', 'manual'),
                        (3, 'XYZ', 'inherited_unknown')))
        db.execute("INSERT INTO instrument_listings VALUES (2,'XNAS','ABC','ABC','ref','verified','proof')")
        db.execute("INSERT INTO instrument_provider_mappings VALUES (2,'tiingo','key','ABC','proof')")
        db.execute("INSERT INTO portfolios VALUES (1,'Fixture','USD')")
        db.execute("INSERT INTO cash_flows VALUES (1,1,'2025-01-02','DEPOSIT',2000,'USD','fixture')")
        db.execute("INSERT INTO transactions VALUES (1,1,1,'2025-01-10','BUY',5,100,'USD','fixture')")
        db.execute("INSERT INTO prices VALUES (1,1,'2025-12-05',100,100,100,100,100,1,'fixture','time')")
        db.execute("INSERT INTO corporate_action_coverage VALUES (1,1,'2025-01-10','2025-12-05','legacy','then')")
        token = (b'r' * 16, b'o' * 16, b'f' * 32)
        db.execute("INSERT INTO operation_receipts VALUES (?, ?, ?, 1, 'cash_deposit', 1, 1)", token)
        db.execute("INSERT INTO instrument_catalog_receipts VALUES (?, ?, ?, 1, 'instrument_create', 2)", token)
        db.executemany("INSERT INTO corporate_actions VALUES (?,?,?,'SPLIT',?,?,?)",
                       [(i, inst, day, ratio, " source ☃\x00 ", "time as originally stored")
                        for i, inst, day, ratio in actions])


def assert_empty(db):
    for table in (*TABLES, "corporate_actions", "instrument_catalog_receipts", "operation_receipts"):
        assert db.execute(f"SELECT * FROM {table}").fetchall() == []


def test_explicit_empty_private_image(tmp_path):
    with private_v4.private_v4_image(scratch_root=tmp_path) as target:
        with closing(get_connection(target, read_only=True)) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (4,)
            lifecycle.read_database_metadata(db)
            private_v4.validate_private_v4_image(db)
            assert_empty(db)
            assert db.execute("SELECT count(*) FROM instruments").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM portfolios").fetchone() == (0,)
    assert not target.exists()


@pytest.mark.parametrize("actions", [
    (),
    ((19, 1, '2025-12-05', 2.0),),
    ((19, 1, '2025-12-05', 2.0), (37, 2, '2025-06-12', 1.1),
     (58, 1, '2026-12-05', float.fromhex("0x0.0000000000001p-1022"))),
])
def test_v3_rows_identity_and_exact_projection_are_preserved(v3, tmp_path, actions):
    populate(v3, actions)
    before = digest(v3)
    with private_v4.private_v4_image(v3, scratch_root=tmp_path) as target:
        with closing(get_connection(v3, read_only=True)) as old, closing(get_connection(target, read_only=True)) as new:
            for table, in old.execute("SELECT name FROM sqlite_schema WHERE type='table'"):
                assert new.execute(f'SELECT * FROM "{table}"').fetchall() == old.execute(
                    f'SELECT * FROM "{table}"').fetchall()
            assert lifecycle.read_database_metadata(new) == lifecycle.read_database_metadata(old)
            assert new.execute("SELECT * FROM corporate_action_projection_heads ORDER BY instrument_id").fetchall() == [
                (i, i) for i in sorted({action[1] for action in actions})
            ]
            members = new.execute("""
                SELECT original_action_id, projection_id, ex_date, ratio_bits, source, fetched_at
                FROM corporate_action_legacy_members ORDER BY original_action_id
            """).fetchall()
            assert members == [(i, inst, day, pack(">d", ratio), " source ☃\x00 ", "time as originally stored")
                               for i, inst, day, ratio in actions]
            if actions:
                for db in (old, new):
                    assert get_positions(db, 1, '2025-12-04').iloc[0]['quantity'] == 5
                    assert get_positions(db, 1, '2025-12-05').iloc[0]['quantity'] == 10
                    basis = get_cost_basis(db, 1, '2025-12-05').iloc[0]
                    assert (basis['total_cost'], basis['average_cost']) == (500, 50)
            private_v4.validate_private_v4_image(new)
    assert digest(v3) == before and not target.exists()


@pytest.mark.parametrize(("alteration", "message"), [
    ("UPDATE corporate_actions SET ratio=9e999", "finite positive binary64"),
    ("UPDATE corporate_actions SET ratio='abc'", "finite positive binary64"),
    ("UPDATE corporate_actions SET ex_date='2025-02-29'", "canonical calendar date"),
    ("UPDATE corporate_actions SET source=x'736f75726365'", "metadata must be text"),
])
def test_v3_allowed_values_that_cannot_be_preserved_are_rejected(v3, tmp_path, alteration, message):
    populate(v3, ((19, 1, '2025-12-05', 2),))
    with closing(get_connection(v3)) as db, db:
        db.execute(alteration)
        lifecycle.validate_v3_image(db)
    before = digest(v3)
    with pytest.raises(ERROR, match=message), private_v4.private_v4_image(v3, scratch_root=tmp_path):
        pytest.fail("An invalid private image was exposed.")
    assert digest(v3) == before and list(tmp_path.iterdir()) == [v3]


@pytest.mark.parametrize(("field", "value", "message"), [
    ("ratio", "0", "finite positive binary64"),
    ("ratio", "-1", "finite positive binary64"),
    ("action_type", "'MERGER'", "Unsupported legacy corporate-action classification"),
])
def test_invalid_ratio_or_classification_in_a_corrupted_v3_source(v3, tmp_path, field, value, message):
    populate(v3, ((19, 1, '2025-12-05', 2),))
    with closing(get_connection(v3)) as db, db:
        db.execute("PRAGMA ignore_check_constraints=ON")
        db.execute(f"UPDATE corporate_actions SET {field}={value}")
    before = digest(v3)
    with pytest.raises(ERROR, match=message), private_v4.private_v4_image(v3, scratch_root=tmp_path):
        pytest.fail("A constraint-violating image was exposed.")
    assert digest(v3) == before and list(tmp_path.iterdir()) == [v3]


def test_wal_source_is_rejected_without_opening_or_creating_sidecars(v3, tmp_path):
    with closing(get_connection(v3)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    before = digest(v3)
    assert list(tmp_path.iterdir()) == [v3]
    with pytest.raises(ERROR, match="standalone V3 source"), private_v4.private_v4_image(v3, scratch_root=tmp_path):
        pytest.fail("A WAL source was accepted.")
    assert digest(v3) == before and list(tmp_path.iterdir()) == [v3]


@pytest.mark.parametrize("failure", ["ddl", "members", "semantic"])
def test_private_failure_preserves_source_and_discards_staging(v3, tmp_path, monkeypatch, failure):
    populate(v3, ((19, 1, '2025-12-05', 2),))
    before = digest(v3)
    if failure == "ddl":
        statements = private_v4.private_v4_projection_statements()
        monkeypatch.setattr(private_v4, "private_v4_projection_statements",
                            lambda: (*statements[:1], "SYNTHETIC FAILURE"))
        error = sqlite3.OperationalError
    elif failure == "members":
        def broken_members(connection):
            yield next(private_v4_members(connection))
            raise ERROR("injected membership failure")

        private_v4_members = private_v4._legacy_members
        monkeypatch.setattr(private_v4, "_legacy_members", broken_members)
        error = ERROR
    else:
        def reject(connection):
            assert connection.in_transaction
            assert connection.execute("PRAGMA user_version").fetchone() == (4,)
            raise ERROR("injected validation failure")

        monkeypatch.setattr(private_v4, "validate_private_v4_image", reject)
        error = ERROR
    with pytest.raises(error), private_v4.private_v4_image(v3, scratch_root=tmp_path):
        pytest.fail("A partial staged image was exposed.")
    assert digest(v3) == before and list(tmp_path.iterdir()) == [v3]


@pytest.mark.parametrize("mutation", [
    "DELETE FROM corporate_action_active_bindings WHERE action_id=19",
    "DELETE FROM corporate_action_legacy_members WHERE original_action_id=19",
    "INSERT INTO corporate_action_legacy_members VALUES (1,'2025-05-01','SPLIT',100,zeroblob(8),'extra','extra')",
    "INSERT INTO corporate_action_projection_versions VALUES (3,3,'legacy_baseline')",
    ("INSERT INTO corporate_action_projection_versions VALUES (3,3,'legacy_baseline');"
     "INSERT INTO corporate_action_projection_heads VALUES (3,3)"),
    "UPDATE corporate_action_active_bindings SET ex_date='2025-12-06' WHERE action_id=19",
    "UPDATE corporate_action_active_bindings SET projection_id=2,ex_date='2025-06-12' WHERE action_id=19",
    "UPDATE corporate_action_legacy_members SET original_action_id=99 WHERE original_action_id=19",
    "UPDATE corporate_action_legacy_members SET ratio_bits=x'4000000000000001' WHERE original_action_id=19",
    "UPDATE corporate_action_legacy_members SET ratio_bits=x'7ff0000000000000' WHERE original_action_id=19",
    "UPDATE corporate_action_legacy_members SET source='changed' WHERE original_action_id=19",
    "UPDATE corporate_action_legacy_members SET fetched_at='changed' WHERE original_action_id=19",
    "UPDATE corporate_actions SET source=CAST(source AS BLOB) WHERE id=19",
    "INSERT INTO corporate_actions VALUES (72,3,'2025-12-05','SPLIT',2,'extra','extra')",
])
def test_semantic_validation_rejects_inconsistency_despite_sqlite_checks(v3, tmp_path, mutation):
    populate(v3, ((19, 1, '2025-12-05', 2), (37, 2, '2025-06-12', 1.1)))
    with private_v4.private_v4_image(v3, scratch_root=tmp_path) as target:
        with closing(get_connection(target)) as db:
            # Free the second member's slot so the wrong-instrument binding can be inserted.
            if "SET projection_id=2" in mutation:
                db.execute("DELETE FROM corporate_action_active_bindings WHERE action_id=37")
            db.executescript(mutation)
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            with pytest.raises(ERROR, match="Legacy projection|Active corporate action"):
                private_v4.validate_private_v4_image(db)


@pytest.mark.parametrize(("mutation", "message"), [
    ("DELETE FROM corporate_action_projection_heads WHERE instrument_id=1", "foreign-key violations"),
    ("DELETE FROM corporate_action_projection_versions WHERE instrument_id=1", "foreign-key violations"),
    ("UPDATE corporate_action_active_bindings SET projection_id=90", "foreign-key violations"),
    ("UPDATE corporate_action_active_bindings SET action_type='MERGER'", "integrity check failed"),
    ("UPDATE corporate_action_projection_versions SET origin='verified'", "integrity check failed"),
    ("DROP TABLE corporate_action_active_bindings", "Incompatible private V4 schema"),
    ("DROP INDEX corporate_action_one_legacy_projection", "Incompatible private V4 schema"),
    ("CREATE TABLE extra (value INTEGER)", "Incompatible private V4 schema"),
    ("PRAGMA user_version=5", "requires schema version 4"),
])
def test_structural_constraints_and_future_version_rejection(v3, tmp_path, mutation, message):
    populate(v3, ((19, 1, '2025-12-05', 2),))
    with private_v4.private_v4_image(v3, scratch_root=tmp_path) as target:
        with closing(get_connection(target)) as db:
            db.executescript("PRAGMA foreign_keys=OFF; PRAGMA ignore_check_constraints=ON;" +
                             mutation + "; PRAGMA ignore_check_constraints=OFF;")
            with pytest.raises(ERROR, match=message):
                private_v4.validate_private_v4_image(db)


@pytest.mark.parametrize("version", [0, 1, 2, 3])
def test_existing_schema_and_private_validator_boundaries(tmp_path, version):
    path = tmp_path / "existing.db"
    with closing(get_connection(path)) as db:
        db.executescript(schema_sql(version))
        db.execute(f"PRAGMA user_version={version}")
        if version >= 2:
            db.execute("INSERT INTO database_metadata VALUES (1, ?, ?)", (b'd' * 16, b'e' * 16))
        assert lifecycle.validate_offline_image(db) == version
        with pytest.raises(ERROR, match="requires schema version 4"):
            private_v4.validate_private_v4_image(db)


def test_v4_read_admission_does_not_open_any_managed_write_grant(tmp_path):
    assert (lifecycle.DEFAULT_CREATE_SCHEMA_VERSION, lifecycle.DEFAULT_ADOPT_SCHEMA_VERSION) == (3, 2)
    with pytest.raises(ValueError, match="Unsupported schema version"):
        schema_sql(4)
    managed = tmp_path / "managed"
    with private_v4.private_v4_image(scratch_root=tmp_path) as image:
        managed.mkdir()
        path = managed / lifecycle.DATABASE_NAME
        shutil.copyfile(image, path)
        before = digest(path)
        with closing(get_connection(path, read_only=True)) as db:
            for validator in (lifecycle.validate_offline_image, maintenance._validate_managed):
                assert validator(db) == 4
            with pytest.raises(PermissionError):
                require_legacy_write(db)
        with closing(main.get_connection(path, read_only=True)) as db:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                db.execute("PRAGMA user_version=5")
        writes = ApplicationWrites(path, "override", protected=True, data_root=str(managed))
        assert writes.managed == path
        identity = writes._identity(path)
        for grant in (writes.connect(expected_identity=identity), writes._connect_receipts(identity),
                      writes._connect_catalog(identity), writes._connect_portfolios(identity)):
            with pytest.raises(ApplicationWriteError), grant:
                pytest.fail("Unexpected V4 write grant")
        assert digest(path) == before
