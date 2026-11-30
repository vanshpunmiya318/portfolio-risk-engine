import asyncio
from contextlib import closing
from hashlib import sha256
import json
import os
import subprocess
import sys
from zipfile import ZipFile

import pytest

from managed_fixtures import create_v1

from riskengine.api import main
from riskengine.db import lifecycle, maintenance
from riskengine.db.application_writes import ApplicationWriteError
from riskengine.db.maintenance_lock import MaintenanceError, database_ownership, pending_path
from test_api_cache_policy import request
from test_database_maintenance import connect, db, insert, names


def metadata(path):
    with closing(lifecycle.get_connection(path, read_only=True)) as connection:
        return lifecycle.read_database_metadata(connection)


def receipts(path):
    with closing(lifecycle.get_connection(path, read_only=True)) as connection:
        return connection.execute("SELECT * FROM operation_receipts ORDER BY write_epoch, operation_id").fetchall()


def add_receipt(path):
    with closing(connect(path)) as connection:
        epoch = lifecycle.read_database_metadata(connection).active_write_epoch
        connection.execute(
            "INSERT INTO operation_receipts VALUES (?, ?, ?, 1, 'buy', 1, 1)",
            (epoch, b"o" * 16, b"f" * 32),
        )


@pytest.mark.parametrize("command", ["verify", "restore"])
def test_missing_bundle_cli_preserves_active_database(tmp_path, monkeypatch, capsys, command):
    active = lifecycle.create_database(tmp_path / "managed", schema=2)
    before = active.read_bytes()
    args = ["maintenance", command, str(tmp_path / "missing.riskbackup")]
    if command == "restore":
        args += ["--data-root", str(active.parent), "--confirm"]
    monkeypatch.setattr(sys, "argv", args)
    assert maintenance.main() == 1
    message = capsys.readouterr().err
    assert "Backup bundle does not exist" in message
    assert "missing_target" not in message
    assert active.read_bytes() == before
    assert not pending_path(active).exists()
    assert not (active.parent / "backups").exists()


def test_migration_preserves_v1_backup_and_refuses_repeat(db):
    insert(db, 7, "Original")
    before = db.read_bytes()
    result = maintenance.migrate_database(db.parent)
    assert names(db) == [(7, "Original")]
    assert lifecycle.inspect_database(db) == 2
    assert result.source_digest == sha256(before).hexdigest()
    assert result.safety_backup_digest == maintenance.verify_backup(result.preserved).sha256
    with ZipFile(result.preserved) as archive:
        assert archive.read("portfolio.db") == before
    assert maintenance.verify_backup(result.preserved).schema_version == 1
    assert result.activated_digest == sha256(db.read_bytes()).hexdigest()
    before_repeat = db.read_bytes()
    with pytest.raises(MaintenanceError, match="already active"):
        maintenance.migrate_database(db.parent)
    assert db.read_bytes() == before_repeat
    assert list(result.preserved.parent.glob("pre-migration-*")) == [result.preserved]


def test_migration_refuses_prohibited_targets_and_ownership(db, tmp_path):
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="outside"):
        maintenance.migrate_database(main.ROOT / "data")
    with pytest.raises(ApplicationWriteError, match="missing_target"):
        maintenance.migrate_database(tmp_path / "unmanaged")
    with database_ownership(db):
        with pytest.raises(MaintenanceError, match="in use"):
            maintenance.migrate_database(db.parent)
    sidecar = db.with_name(db.name + "-wal")
    sidecar.touch()
    with pytest.raises(MaintenanceError, match="sidecars"):
        maintenance.migrate_database(db.parent)
    sidecar.unlink()
    for version, message in ((0, "managed schema"), (99, "Unsupported schema")):
        with closing(connect(db)) as connection:
            connection.execute(f"PRAGMA user_version={version}")
        with pytest.raises(lifecycle.DatabaseLifecycleError, match=message):
            maintenance.migrate_database(db.parent)
    assert not (db.parent / "backups").exists()


def test_v2_backup_preserves_receipts_and_restore_rotates_epoch(db, tmp_path):
    insert(db, 1, "Saved")
    maintenance.migrate_database(db.parent)
    add_receipt(db)
    original_metadata, original_receipts = metadata(db), receipts(db)
    bundle = maintenance.create_backup(db.parent)
    bundle_bytes = bundle.read_bytes()
    info = maintenance.verify_backup(bundle)
    assert (info.format_version, info.schema_version) == (1, 2)
    extracted = tmp_path / "extracted.db"
    maintenance._extract_backup(bundle, extracted)
    assert metadata(extracted) == metadata(db) == original_metadata
    assert receipts(extracted) == receipts(db) == original_receipts
    result = maintenance.restore_backup(bundle, db.parent)
    assert bundle.read_bytes() == bundle_bytes
    assert metadata(db).database_id == original_metadata.database_id
    assert metadata(db).active_write_epoch != original_metadata.active_write_epoch
    assert receipts(db) == original_receipts
    assert result.source_digest == info.sha256
    assert result.activated_digest == sha256(db.read_bytes()).hexdigest() != info.sha256
    assert result.safety_backup_digest == maintenance.verify_backup(result.preserved).sha256


def test_cross_version_restore_never_activates_v1_over_v2(db, tmp_path):
    insert(db, 1, "Saved")
    v1 = maintenance.create_backup(db.parent)
    original_v1 = v1.read_bytes()
    maintenance.migrate_database(db.parent)
    migrated = metadata(db)
    v2 = maintenance.create_backup(db.parent)
    another_v1 = create_v1(tmp_path / "another")
    maintenance.restore_backup(v2, another_v1.parent)
    assert lifecycle.inspect_database(another_v1) == 2
    assert metadata(another_v1).database_id == migrated.database_id
    assert metadata(another_v1).active_write_epoch != migrated.active_write_epoch
    result = maintenance.restore_backup(v1, db.parent)
    assert lifecycle.inspect_database(db) == 2
    assert names(db) == [(1, "Saved")]
    assert metadata(db).database_id != migrated.database_id
    assert metadata(db).active_write_epoch != migrated.active_write_epoch
    assert result.source_digest != result.activated_digest and v1.read_bytes() == original_v1
    assert maintenance.verify_backup(result.preserved).schema_version == 2


@pytest.mark.parametrize("defect", ["wrong_version", "unknown_version", "bad_digest", "corrupt_metadata"])
def test_v2_bundle_rejects_mismatch_and_corruption(db, tmp_path, defect):
    maintenance.migrate_database(db.parent)
    bundle = maintenance.create_backup(db.parent)
    with ZipFile(bundle) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        image = archive.read("portfolio.db")
    if defect == "wrong_version":
        manifest["schema_version"] = 1
    elif defect == "unknown_version":
        manifest["schema_version"] = 9
    elif defect == "bad_digest":
        manifest["sha256"] = "0" * 64
    else:
        altered = tmp_path / "malformed.db"
        altered.write_bytes(image)
        with closing(connect(altered)) as connection:
            connection.execute("PRAGMA ignore_check_constraints=ON")
            connection.execute("UPDATE database_metadata SET active_write_epoch=database_id")
        image = altered.read_bytes()
        manifest.update(size=len(image), sha256=sha256(image).hexdigest())
    invalid = tmp_path / "invalid.riskbackup"
    with ZipFile(invalid, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("portfolio.db", image)
    before = db.read_bytes()
    with pytest.raises(lifecycle.DatabaseLifecycleError):
        maintenance.verify_backup(invalid)
    with pytest.raises(lifecycle.DatabaseLifecycleError):
        maintenance.restore_backup(invalid, db.parent)
    assert db.read_bytes() == before and not pending_path(db).exists()


@pytest.mark.parametrize("operation", ["migrate", "restore"])
@pytest.mark.parametrize("point", [
    "backup", "safety_verify", "staging", "before_marker", "replace", "verify_active", "cleanup_marker",
])
def test_interruption_keeps_verified_states_and_evidence(db, monkeypatch, operation, point):
    insert(db, 1, "Saved")
    bundle = maintenance.create_backup(db.parent)
    if operation == "restore":
        maintenance.migrate_database(db.parent)
    insert(db, 2, "Current")
    previous = sha256(db.read_bytes()).hexdigest()
    original_check = maintenance._check_active
    marker = pending_path(db)

    def fail(*args, **kwargs):
        raise OSError("injected " + point)

    with monkeypatch.context() as faults:
        if point == "cleanup_marker":
            original_unlink = type(marker).unlink

            def unlink(path, *args, **kwargs):
                if path == marker:
                    fail()
                return original_unlink(path, *args, **kwargs)

            faults.setattr(type(marker), "unlink", unlink)
        else:
            owner, method = {
                "backup": (maintenance, "_backup"),
                "safety_verify": (maintenance, "verify_backup"),
                "staging": (maintenance, "_prepare_v2_staged_image"),
                "before_marker": (maintenance, "_write_marker"),
                "replace": (os, "replace"),
                "verify_active": (maintenance, "_check_active"),
            }[point]
            faults.setattr(owner, method, fail)
        with pytest.raises(OSError, match="injected " + point):
            if operation == "migrate":
                maintenance.migrate_database(db.parent)
            else:
                maintenance.restore_backup(bundle, db.parent)

    preserved = list(bundle.parent.glob(f"pre-{'migration' if operation == 'migrate' else 'restore'}-*"))
    assert len(preserved) == (0 if point == "backup" else 1)
    if preserved:
        safety = maintenance.verify_backup(preserved[0])
        assert safety.sha256 == previous
    replaced = point in ("verify_active", "cleanup_marker")
    assert (sha256(db.read_bytes()).hexdigest() != previous) == replaced
    if point in ("replace", "verify_active", "cleanup_marker"):
        recorded = json.loads(marker.read_text())
        assert recorded["previous"] == previous
        assert recorded["safety_backup_digest"] == safety.sha256
        assert recorded["source_digest"] == (previous if operation == "migrate" else maintenance.verify_backup(bundle).sha256)
        assert recorded["expected"] != recorded["source_digest"]
        original_check(db, recorded["expected"] if replaced else previous)
        monkeypatch.setenv("RISKENGINE_DB", str(db))
        monkeypatch.delenv("RISKENGINE_DEMO", raising=False)

        async def startup():
            async with main.app.router.lifespan_context(main.app):
                pytest.fail("Pending maintenance admitted application startup")

        with pytest.raises(MaintenanceError, match="Unresolved"):
            asyncio.run(startup())
        assert maintenance.check_active(db.parent) == db
        assert request(main.app, "/ready")[0] == 200
    assert not marker.exists()
    assert lifecycle.inspect_database(db) == (2 if replaced or operation == "restore" else 1)


def test_v2_hot_journal_recovers_same_epoch_and_receipts(db):
    insert(db, 1, "a" * 1_000_000)
    maintenance.migrate_database(db.parent)
    add_receipt(db)
    before = metadata(db), receipts(db)
    original = db.read_bytes()
    child = """
import os, sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
connection.execute("PRAGMA cache_size=4")
connection.execute("BEGIN IMMEDIATE")
connection.execute("UPDATE database_metadata SET active_write_epoch = ?", (b'x' * 16,))
connection.execute("DELETE FROM operation_receipts")
connection.execute("UPDATE portfolios SET name=?", ("b"*1_100_000,))
os._exit(19)
"""
    assert subprocess.run([sys.executable, "-B", "-c", child, str(db)], timeout=15).returncode == 19
    journal = db.with_name(db.name + "-journal")
    interrupted = db.read_bytes(), journal.read_bytes()
    assert interrupted[0] != original and len(interrupted[1]) > 512
    result = maintenance.recover_database(db.parent)
    assert (metadata(db), receipts(db)) == before
    assert ((result.preserved / db.name).read_bytes(), (result.preserved / journal.name).read_bytes()) == interrupted
    assert not journal.exists() and not pending_path(db).exists()


def test_source_bundle_digest_cannot_acknowledge_unfenced_restore(db, monkeypatch):
    insert(db, 1, "Saved")
    maintenance.migrate_database(db.parent)
    bundle = maintenance.create_backup(db.parent)
    insert(db, 2, "Discarded")

    def interrupt(*args):
        raise OSError("injected after replacement")

    with monkeypatch.context() as faults:
        faults.setattr(maintenance, "_check_active", interrupt)
        with pytest.raises(OSError, match="after replacement"):
            maintenance.restore_backup(bundle, db.parent)
    installed = db.read_bytes()
    with ZipFile(bundle) as archive:
        db.write_bytes(archive.read("portfolio.db"))
    with pytest.raises(MaintenanceError, match="recorded valid states"):
        maintenance.check_active(db.parent)
    assert pending_path(db).exists()
    db.write_bytes(installed)
    assert maintenance.check_active(db.parent) == db
