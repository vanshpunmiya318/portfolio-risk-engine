from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from managed_fixtures import create_v1
from riskengine.db import lifecycle, maintenance
from riskengine.db.application_writes import ApplicationWriteError, _validate_receipt_database
from riskengine.db.connection import get_connection
from riskengine.db.maintenance_lock import (
    MaintenanceError, application_database_ownership, database_ownership, pending_path,
)
from riskengine.db.schema.loader import v2_schema_statements
from riskengine.api import main as api
from test_api_cache_policy import request as asgi_request


@pytest.fixture
def active(tmp_path):
    return lifecycle.create_database(tmp_path / "managed", schema=2)


def seed(path):
    with closing(get_connection(path)) as db, db:
        epoch = lifecycle.read_database_metadata(db).active_write_epoch
        db.executescript("""
            INSERT INTO portfolios VALUES (1,'USD account','USD'), (2,'EUR account','EUR');
            INSERT INTO instruments VALUES (7,' Legacy ','Legacy',' old class ','EUR',NULL,'test');
            INSERT INTO instruments VALUES (8,'ODD','Odd','Historic','USD',X'4142','tiingo');
            INSERT INTO transactions VALUES (11,2,7,'2026-01-05','BUY',0.125,16.75,'EUR','test');
            INSERT INTO cash_flows VALUES (21,2,'2026-01-05','DEPOSIT',10.125,'EUR','test');
            INSERT INTO cash_flows VALUES (22,1,'2026-01-05','DEPOSIT',100,'USD','test');
            INSERT INTO prices VALUES (31,7,'2026-01-05',16,17,15,16,16,1,'test','test');
            INSERT INTO corporate_actions VALUES (41,7,'2026-01-06','SPLIT',2,'test','test');
            INSERT INTO corporate_action_coverage VALUES (51,7,'2026-01-05','2026-01-06','tiingo','test');
        """)
        db.executemany("INSERT INTO operation_receipts VALUES (?, ?, ?, 1, 'cash_deposit', ?, ?)", [
            (epoch, b"o" * 16, b"f" * 32, 2, 21), (b"h" * 16, b"o" * 16, bytes(range(32)), 1, 22),
        ])


def backups(active):
    return list((active.parent / "backups").glob("*.riskbackup"))


def workspaces(active):
    return list(active.parent.glob(".portfolio-maintenance-*"))


def original_image(bundle):
    with ZipFile(bundle) as archive:
        return archive.read("portfolio.db")


@pytest.mark.parametrize("populated", [False, True])
def test_private_activation_and_public_gates(active, tmp_path, populated):
    if populated:
        seed(active)
    original = active.read_bytes()
    result = maintenance._migrate_v2_to_v3(active.parent)
    assert result.database == active
    assert result.source_digest == result.safety_backup_digest == sha256(original).hexdigest()
    assert result.activated_digest == sha256(active.read_bytes()).hexdigest()
    assert original_image(result.preserved) == original
    assert maintenance.verify_backup(result.preserved).schema_version == 2
    assert not pending_path(active).exists() and workspaces(active) == []
    source = tmp_path / "before.db"
    source.write_bytes(original)
    with closing(get_connection(source, read_only=True)) as before, closing(get_connection(active, read_only=True)) as after:
        lifecycle._verify_v3_preservation(before, after)
        assert lifecycle.read_database_metadata(before) == lifecycle.read_database_metadata(after)
        assert after.execute("SELECT sql FROM sqlite_schema WHERE name='instruments'").fetchone()[0].startswith('CREATE TABLE "instruments"')
        _validate_receipt_database(after)
    for operation in (maintenance.migrate_database, maintenance._migrate_v2_to_v3):
        with pytest.raises(lifecycle.DatabaseLifecycleError):
            operation(active.parent)
    assert lifecycle.inspect_database(active) == 3
    assert backups(active) == [result.preserved]
    assert lifecycle.DEFAULT_ADOPT_SCHEMA_VERSION == 2
    assert sha256(active.read_bytes()).hexdigest() == result.activated_digest


@pytest.mark.parametrize("statement,table", [
    ("DELETE FROM prices WHERE id=31", "prices"),
    ("INSERT INTO cash_flows VALUES (99,1,'2026-01-01','DEPOSIT',1,'USD','test')", "cash_flows"),
    ("UPDATE transactions SET id=99", "transactions"),
    ("UPDATE transactions SET price=price+0.25", "transactions"),
    ("UPDATE instruments SET sector='AB' WHERE id=8", "instruments"),
    ("UPDATE portfolios SET name='Changed' WHERE id=2", "portfolios"),
    ("UPDATE database_metadata SET database_id=randomblob(16)", "database_metadata"),
    ("UPDATE database_metadata SET active_write_epoch=randomblob(16)", "database_metadata"),
    ("UPDATE operation_receipts SET fingerprint=zeroblob(32)", "operation_receipts"),
    ("UPDATE operation_receipts SET effect_id=23 WHERE effect_id=21", "operation_receipts"),
    ("UPDATE corporate_actions SET ratio=3", "corporate_actions"),
    ("UPDATE corporate_action_coverage SET end_date='2026-01-07'", "corporate_action_coverage"),
])
def test_preservation_detects_actual_row_or_storage_class_change(active, tmp_path, statement, table):
    seed(active)
    stage = tmp_path / "stage.db"
    stage.write_bytes(active.read_bytes())
    with closing(get_connection(active, read_only=True)) as source, closing(get_connection(stage)) as staged:
        lifecycle._prepare_v3_staged_image(staged)
        staged.execute(statement)
        with pytest.raises(lifecycle.DatabaseLifecycleError, match=f"did not preserve rows in {table}"):
            lifecycle._verify_v3_preservation(source, staged)


def test_preservation_detects_dependent_schema_and_nonempty_catalog(active, tmp_path):
    stage = tmp_path / "stage.db"
    stage.write_bytes(active.read_bytes())
    with closing(get_connection(active, read_only=True)) as source, closing(get_connection(stage)) as staged:
        lifecycle._prepare_v3_staged_image(staged)
        staged.execute("INSERT INTO instruments VALUES (1,'ABC','Name','Equity','USD',NULL,'test','inherited_unknown')")
        staged.commit()
        # Make the same inherited instrument visible in the source before comparing the catalog.
        with closing(get_connection(active)) as writer, writer:
            writer.execute("INSERT INTO instruments VALUES (1,'ABC','Name','Equity','USD',NULL,'test')")
        staged.execute("INSERT INTO instrument_listings VALUES (1,'XNAS','ABC','ABC','Evidence','user_supplied',NULL)")
        with pytest.raises(lifecycle.DatabaseLifecycleError, match="must be empty"):
            lifecycle._verify_v3_preservation(source, staged)
        staged.execute("CREATE INDEX unexpected ON transactions(instrument_id)")
        with pytest.raises(lifecycle.DatabaseLifecycleError, match="Incompatible database schema"):
            lifecycle._verify_v3_preservation(source, staged)


def interruption(*args, **kwargs):
    raise RuntimeError("injected interruption")


@pytest.mark.parametrize("boundary,backup_expected", [
    ("_standalone", False), ("_backup", False), ("verify_backup", True),
    ("_prepare_v3_staged_image", True), ("_verify_v3_preservation", True), ("_write_marker", True),
])
def test_pre_marker_failures_preserve_source(active, monkeypatch, boundary, backup_expected):
    original = active.read_bytes()
    monkeypatch.setattr(maintenance, boundary, interruption)
    with pytest.raises(RuntimeError, match="injected"):
        maintenance._migrate_v2_to_v3(active.parent)
    assert active.read_bytes() == original
    assert not pending_path(active).exists() and workspaces(active) == []
    assert len(backups(active)) == int(backup_expected)
    if backup_expected:
        assert original_image(backups(active)[0]) == original
    with application_database_ownership(active):
        pass


@pytest.mark.parametrize("failure", ["copy", "before_commit"])
def test_stage_rolls_back_parent_and_version_on_sql_failure(active, monkeypatch, failure):
    seed(active)
    original = active.read_bytes()
    parent, *catalog = lifecycle.v3_catalog_statements()
    if failure == "copy":
        parent = parent.replace("ticker TEXT NOT NULL UNIQUE", "ticker TEXT NOT NULL UNIQUE CHECK (ticker = 'NO')")
    else:
        catalog.append("CREATE TABLE instruments(id INTEGER)")
    monkeypatch.setattr(lifecycle, "v3_catalog_statements", lambda: (parent, *catalog))
    prepare = lifecycle._prepare_v3_staged_image

    def inspect_failed_stage(staged):
        with pytest.raises(sqlite3.Error):
            prepare(staged)
        assert not staged.in_transaction
        assert lifecycle._validate(staged) == 2
        assert staged.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert staged.execute("SELECT ticker FROM instruments WHERE id=7").fetchone() == (" Legacy ",)
        raise RuntimeError("fixture confirmed rollback")

    monkeypatch.setattr(maintenance, "_prepare_v3_staged_image", inspect_failed_stage)
    with pytest.raises(RuntimeError, match="fixture confirmed rollback"):
        maintenance._migrate_v2_to_v3(active.parent)
    assert active.read_bytes() == original_image(backups(active)[0]) == original
    assert not pending_path(active).exists() and workspaces(active) == []


@pytest.mark.parametrize("boundary,version", [("after_marker", 2), ("replace", 2), ("verify", 3), ("ack", 3)])
def test_post_marker_failures_are_privately_acknowledged(active, monkeypatch, boundary, version):
    seed(active)
    original = active.read_bytes()
    marker = pending_path(active)
    with monkeypatch.context() as patch:
        if boundary == "after_marker":
            write = maintenance._write_marker

            def stop_after_write(*args, **kwargs):
                write(*args, **kwargs)
                interruption()

            patch.setattr(maintenance, "_write_marker", stop_after_write)
        elif boundary == "replace":
            patch.setattr(os, "replace", interruption)
        elif boundary == "verify":
            patch.setattr(maintenance, "_check_active_v3", interruption)
        else:
            unlink = Path.unlink

            def stop_before_unlink(path, *args, **kwargs):
                if path == marker:
                    interruption()
                return unlink(path, *args, **kwargs)

            patch.setattr(Path, "unlink", stop_before_unlink)
        with pytest.raises(RuntimeError, match="injected"):
            maintenance._migrate_v2_to_v3(active.parent)
    assert len(workspaces(active)) == 1
    assert original_image(backups(active)[0]) == original
    evidence = json.loads(marker.read_text())
    assert evidence["schema_transition"] == [2, 3]
    assert evidence["safety_backup"] == backups(active)[0].name
    assert evidence["previous"] == evidence["source_digest"] == evidence["safety_backup_digest"] == sha256(original).hexdigest()
    assert sha256(active.read_bytes()).hexdigest() == evidence["previous" if version == 2 else "expected"]
    with pytest.raises(MaintenanceError, match="Unresolved database maintenance"):
        with application_database_ownership(active):
            pass
    assert maintenance.check_active(active.parent) == active
    assert not marker.exists()
    assert original_image(backups(active)[0]) == original
    # Acknowledgement never deletes retained private evidence.
    assert len(workspaces(active)) == 1


@pytest.mark.parametrize("damage", ["active", "missing_backup", "corrupt_backup", "bad_marker", "missing_marker", "sidecar"])
def test_unproven_recovery_state_preserves_evidence(active, monkeypatch, damage):
    original = active.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "_check_active_v3", interruption)
        with pytest.raises(RuntimeError):
            maintenance._migrate_v2_to_v3(active.parent)
    marker = pending_path(active)
    backup, = backups(active)
    assert original_image(backup) == original
    if damage == "active":
        with closing(get_connection(active)) as db, db:
            db.execute("INSERT INTO portfolios VALUES (1,'Different','USD')")
    elif damage == "missing_backup":
        backup.rename(backup.with_suffix(".retained"))
    elif damage == "corrupt_backup":
        backup.rename(backup.with_suffix(".retained"))
        backup.write_bytes(b"corrupt backup")
    elif damage == "bad_marker":
        marker.write_text("{partial", encoding="utf-8")
    elif damage == "missing_marker":
        marker.rename(marker.with_suffix(".retained"))
    else:
        active.with_name(active.name + "-journal").write_bytes(b"unresolved")
    before = active.read_bytes()
    with pytest.raises((MaintenanceError, ApplicationWriteError)):
        maintenance.check_active(active.parent)
    assert marker.exists() == (damage != "missing_marker")
    assert active.read_bytes() == before and len(workspaces(active)) == 1
    retained = backup.with_suffix(".retained") if damage in {"missing_backup", "corrupt_backup"} else backup
    assert original_image(retained) == original


@pytest.mark.parametrize("change", ["identity", "sidecar"])
def test_late_source_change_prevents_activation(active, monkeypatch, change):
    original = active.read_bytes()
    verify = maintenance.verify_backup
    calls = 0

    def verify_then_swap(bundle):
        nonlocal calls
        info = verify(bundle)
        calls += 1
        if calls == 2:
            if change == "identity":
                newer = active.with_name("same-bytes.db")
                newer.write_bytes(original)
                os.replace(newer, active)
            else:
                active.with_name(active.name + "-journal").write_bytes(b"unresolved")
        return info

    monkeypatch.setattr(maintenance, "verify_backup", verify_then_swap)
    with pytest.raises(MaintenanceError, match="changed before activation"):
        maintenance._migrate_v2_to_v3(active.parent)
    assert calls == 2 and not pending_path(active).exists()
    assert active.read_bytes() == original_image(backups(active)[0]) == original


def test_partial_marker_write_preserves_original_and_stage(active, monkeypatch):
    original = active.read_bytes()
    marker = pending_path(active)

    def partial_marker(*args, **kwargs):
        marker.write_text("{partial", encoding="utf-8")
        interruption()

    monkeypatch.setattr(maintenance, "_write_marker", partial_marker)
    with pytest.raises(RuntimeError, match="injected"):
        maintenance._migrate_v2_to_v3(active.parent)
    assert active.read_bytes() == original_image(backups(active)[0]) == original
    assert len(workspaces(active)) == 1
    with pytest.raises(MaintenanceError, match="Pending marker is invalid"):
        maintenance.check_active(active.parent)
    with pytest.raises(MaintenanceError, match="Unresolved database maintenance"):
        maintenance._migrate_v2_to_v3(active.parent)
    assert marker.read_text() == "{partial"


def test_sidecars_and_ownership_are_refused(active):
    before = active.read_bytes()
    with database_ownership(active):
        with pytest.raises(MaintenanceError, match="in use"):
            maintenance._migrate_v2_to_v3(active.parent)
    journal = active.with_name(active.name + "-journal")
    journal.write_bytes(b"preserve me")
    with pytest.raises(MaintenanceError, match="sidecars"):
        maintenance._migrate_v2_to_v3(active.parent)
    assert active.read_bytes() == before and journal.read_bytes() == b"preserve me"
    assert not pending_path(active).exists() and backups(active) == []


@pytest.mark.parametrize("source", ["v1", "future", "extra_schema", "wal", "missing_metadata"])
def test_invalid_sources_do_not_produce_a_backup(active, tmp_path, source):
    if source == "v1":
        active = create_v1(tmp_path / "v1")
    else:
        with closing(get_connection(active)) as db:
            if source == "future":
                db.execute("PRAGMA user_version=4")
            elif source == "extra_schema":
                db.execute("CREATE INDEX extra ON transactions(instrument_id)")
            elif source == "wal":
                assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            else:
                db.executescript("DROP TRIGGER preserve_database_metadata; DELETE FROM database_metadata;")
                db.execute(v2_schema_statements()[1])
    before = active.read_bytes()
    with pytest.raises(lifecycle.DatabaseLifecycleError):
        maintenance._migrate_v2_to_v3(active.parent)
    assert active.read_bytes() == before and not pending_path(active).exists() and backups(active) == []


def managed_fixture(root, version):
    if version == 1:
        path = create_v1(root)
        with closing(get_connection(path)) as db, db:
            db.execute("INSERT INTO portfolios VALUES (1,'Older','EUR')")
            db.execute("INSERT INTO cash_flows VALUES (9,1,'2026-01-01','DEPOSIT',100,'EUR','test')")
        return path
    path = lifecycle.create_database(root, schema=2)
    seed(path)
    if version == 3:
        maintenance.migrate_database(root, to_version=3)
        with closing(get_connection(path)) as db, db:
            db.execute("INSERT INTO instruments VALUES (99,'XNAS:ABC','New','etf','USD',NULL,'tiingo','manual')")
            db.execute("INSERT INTO instrument_listings VALUES (99,'XNAS','ABC','ABC','Listing','verified','Verified')")
            db.execute("INSERT INTO instrument_provider_mappings VALUES (99,'tiingo','listing-99','ABC','Proof')")
            db.execute("INSERT INTO instrument_catalog_receipts VALUES (?, ?, ?, 1, 'instrument_create', 99)",
                       (b"c" * 16, b"o" * 16, b"g" * 32))
    return path


@pytest.mark.parametrize("source_version", [1, 2, 3])
@pytest.mark.parametrize("target_version", [1, 2, 3])
def test_complete_restore_matrix(tmp_path, source_version, target_version):
    source = managed_fixture(tmp_path / "source", source_version)
    target = managed_fixture(tmp_path / "target", target_version)
    source_before = source.read_bytes()
    target_before = target.read_bytes()
    bundle = maintenance.create_backup(source.parent)
    assert maintenance.verify_backup(bundle).schema_version == source_version
    prior = maintenance._offline_metadata(source) if source_version in (2, 3) else None
    displaced = maintenance._offline_metadata(target) if target_version in (2, 3) else None
    if source_version == 3 and target_version != 3:
        with pytest.raises(MaintenanceError, match="existing V3 target"):
            maintenance.restore_backup(bundle, target.parent)
        assert target.read_bytes() == target_before and not pending_path(target).exists()
    else:
        upgrade = target_version == 3 and source_version != 3
        if upgrade:
            with pytest.raises(MaintenanceError, match="explicit upgrade-and-restore"):
                maintenance.restore_backup(bundle, target.parent)
            assert target.read_bytes() == target_before and not pending_path(target).exists()
        result = maintenance.restore_backup(bundle, target.parent, upgrade_to_v3=upgrade)
        expected = max(source_version, target_version)
        assert lifecycle.inspect_database(target) == expected
        assert original_image(result.preserved) == target_before
        assert not pending_path(target).exists()
        with closing(get_connection(source, read_only=True)) as original, closing(get_connection(target, read_only=True)) as restored:
            lifecycle._verify_offline_rows(original, restored, source_version, metadata_changed=True)
            if expected in (2, 3):
                after = lifecycle.read_database_metadata(restored)
                if prior:
                    assert after.database_id == prior.database_id and after.active_write_epoch != prior.active_write_epoch
                elif displaced:
                    assert after.database_id != displaced.database_id
                if displaced:
                    assert after.active_write_epoch != displaced.active_write_epoch
                assert not lifecycle._epoch_in_receipts(restored, expected, after.active_write_epoch)
            if upgrade:
                for table in ("instrument_listings", "instrument_provider_mappings", "instrument_catalog_receipts"):
                    assert restored.execute(f"SELECT * FROM {table}").fetchall() == []
    assert source.read_bytes() == source_before


def test_v3_backup_corruption_and_mismatched_manifest(tmp_path):
    path = managed_fixture(tmp_path / "source", 3)
    original = path.read_bytes()
    bundle = maintenance.create_backup(path.parent)
    snapshot = original_image(bundle)
    assert maintenance.verify_backup(bundle).sha256 == sha256(snapshot).hexdigest()
    for schema, image in [(2, snapshot), (3, snapshot[:-1] + bytes([snapshot[-1] ^ 1]))]:
        corrupted = tmp_path / f"broken-{schema}.riskbackup"
        with ZipFile(bundle) as incoming, ZipFile(corrupted, "w") as outgoing:
            manifest = json.loads(incoming.read("manifest.json"))
            manifest["schema_version"] = schema
            outgoing.writestr("manifest.json", json.dumps(manifest))
            outgoing.writestr("portfolio.db", image)
        with pytest.raises(MaintenanceError, match="schema version|digest"):
            maintenance.verify_backup(corrupted)
    assert path.read_bytes() == original


def test_v3_preservation_includes_existing_catalog_origin(tmp_path):
    source = managed_fixture(tmp_path / "source", 3)
    candidate = tmp_path / "candidate.db"
    candidate.write_bytes(source.read_bytes())
    with closing(get_connection(source, read_only=True)) as original, closing(get_connection(candidate)) as altered:
        altered.execute("UPDATE instruments SET catalog_origin='inherited_unknown' WHERE id=99")
        with pytest.raises(lifecycle.DatabaseLifecycleError, match="did not preserve rows in instruments"):
            lifecycle._verify_offline_rows(original, altered, 3, metadata_changed=True)


def test_restore_epoch_retries_both_domains_and_tokens(tmp_path, monkeypatch):
    source = managed_fixture(tmp_path / "source", 3)
    target = managed_fixture(tmp_path / "target", 3)
    origin = maintenance._offline_metadata(source)
    displaced = maintenance._offline_metadata(target)
    bundle = maintenance.create_backup(source.parent)
    candidates = iter([bytes(16), origin.database_id, origin.active_write_epoch, displaced.active_write_epoch,
                       b"h" * 16, b"c" * 16, b"n" * 16])
    monkeypatch.setattr(lifecycle, "uuid4", lambda: SimpleNamespace(bytes=next(candidates)))
    maintenance.restore_backup(bundle, target.parent)
    assert maintenance._offline_metadata(target) == lifecycle.DatabaseMetadata(origin.database_id, b"n" * 16)
    assert next(candidates, None) is None


@pytest.mark.parametrize("source_version", [2, 3])
@pytest.mark.parametrize("boundary", ["before_backup", "backup_verify", "before_marker", "after_marker", "replace", "verify", "ack"])
def test_v3_restore_interruption_and_acknowledgement(tmp_path, monkeypatch, source_version, boundary):
    source = managed_fixture(tmp_path / "source", source_version)
    target = managed_fixture(tmp_path / "target", 3)
    original = target.read_bytes()
    bundle = maintenance.create_backup(source.parent)
    source_digest = maintenance.verify_backup(bundle).sha256
    marker = pending_path(target)
    with monkeypatch.context() as patch:
        if boundary == "after_marker":
            write = maintenance._write_marker

            def after_marker(*args, **kwargs):
                write(*args, **kwargs)
                interruption()

            patch.setattr(maintenance, "_write_marker", after_marker)
        elif boundary == "ack":
            unlink = Path.unlink

            def after_verification(path, *args, **kwargs):
                if path == marker:
                    interruption()
                return unlink(path, *args, **kwargs)

            patch.setattr(Path, "unlink", after_verification)
        elif boundary == "replace":
            patch.setattr(os, "replace", interruption)
        else:
            patch.setattr(maintenance, {"before_backup": "_backup", "backup_verify": "verify_backup",
                                        "before_marker": "_write_marker", "verify": "_check_active"}[boundary], interruption)
        with pytest.raises(RuntimeError, match="injected"):
            maintenance.restore_backup(bundle, target.parent, upgrade_to_v3=source_version == 2)
    if boundary in {"before_backup", "backup_verify", "before_marker"}:
        assert target.read_bytes() == original and not marker.exists() and workspaces(target) == []
        if boundary != "before_backup":
            assert original_image(next((target.parent / "backups").glob("pre-restore-*.riskbackup"))) == original
        return
    with pytest.raises(MaintenanceError, match="Unresolved"):
        with application_database_ownership(target):
            pass
    evidence = json.loads(marker.read_text())
    assert evidence["source_digest"] == source_digest
    kept = target.parent / evidence["restore_evidence"]["workspace"] / "restore-source.db"
    assert sha256(kept.read_bytes()).hexdigest() == source_digest
    if boundary in {"after_marker", "replace"}:
        assert target.read_bytes() == original
    else:
        assert sha256(target.read_bytes()).hexdigest() == evidence["expected"]
    maintenance.check_active(target.parent)
    assert not marker.exists() and kept.exists()
    assert original_image(target.parent / "backups" / evidence["safety_backup"]) == original


@pytest.mark.parametrize("damage", ["traversal", "absolute", "wrong_backup", "stale_source", "wrong_epoch", "duplicate"])
def test_restore_recovery_rejects_substituted_evidence(tmp_path, monkeypatch, damage):
    source = managed_fixture(tmp_path / "source", 3)
    target = managed_fixture(tmp_path / "target", 3)
    bundle = maintenance.create_backup(source.parent)
    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "_check_active", interruption)
        with pytest.raises(RuntimeError):
            maintenance.restore_backup(bundle, target.parent)
    marker = pending_path(target)
    data = json.loads(marker.read_text())
    if damage in {"traversal", "absolute"}:
        data["safety_backup"] = "../" + data["safety_backup"] if damage == "traversal" else str(bundle)
    elif damage == "wrong_backup":
        copy = target.parent / "backups" / data["safety_backup"]
        copy.rename(copy.with_suffix(".retained"))
        copy.write_bytes(bundle.read_bytes())
    elif damage == "stale_source":
        preserved = target.parent / data["restore_evidence"]["workspace"] / "restore-source.db"
        preserved.write_bytes(target.read_bytes())
    elif damage == "wrong_epoch":
        data["restore_evidence"]["epoch"] = (b"h" * 16).hex()
    encoded = json.dumps(data)
    marker.write_text(encoded if damage != "duplicate" else '{"previous":null,' + encoded[1:], encoding="utf-8")
    before = target.read_bytes()
    with pytest.raises(MaintenanceError):
        maintenance.check_active(target.parent)
    assert target.read_bytes() == before and marker.exists()


def test_v3_restore_refuses_late_target_identity_change(tmp_path, monkeypatch):
    source = managed_fixture(tmp_path / "source", 3)
    target = managed_fixture(tmp_path / "target", 3)
    original = target.read_bytes()
    bundle = maintenance.create_backup(source.parent)
    verify = maintenance.verify_backup
    calls = 0

    def swap_after_safety_verification(path):
        nonlocal calls
        info = verify(path)
        calls += 1
        if calls == 2:
            replacement = target.with_name("same-bytes.db")
            replacement.write_bytes(original)
            os.replace(replacement, target)
        return info

    monkeypatch.setattr(maintenance, "verify_backup", swap_after_safety_verification)
    with pytest.raises(MaintenanceError, match="changed before replacement"):
        maintenance.restore_backup(bundle, target.parent)
    assert calls == 2 and not pending_path(target).exists() and target.read_bytes() == original
    assert original_image(next((target.parent / "backups").glob("pre-restore-*.riskbackup"))) == original


def test_v3_hot_journal_recovery_and_interrupted_acknowledgement(tmp_path, monkeypatch):
    path = managed_fixture(tmp_path / "managed", 3)
    with closing(get_connection(path)) as connection, connection:
        connection.execute("UPDATE portfolios SET name=? WHERE id=1", ("a" * 1_000_000,))
    original = path.read_bytes()
    script = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA cache_size=4')
db.execute('BEGIN IMMEDIATE')
db.execute('UPDATE portfolios SET name=? WHERE id=1', ('b' * 1_100_000,))
db.execute('DELETE FROM instrument_catalog_receipts')
os._exit(19)
"""
    assert subprocess.run([sys.executable, "-B", "-c", script, str(path)], timeout=20).returncode == 19
    journal = path.with_name(path.name + "-journal")
    interrupted = path.read_bytes(), journal.read_bytes()
    assert interrupted[0] != original and len(interrupted[1]) > 512
    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "_check_active", interruption)
        with pytest.raises(RuntimeError):
            maintenance.recover_database(path.parent)
    marker = pending_path(path)
    data = json.loads(marker.read_text())
    evidence = path.parent / "recovery" / data["recovery_evidence"]["directory"]
    assert ((evidence / path.name).read_bytes(), (evidence / journal.name).read_bytes()) == interrupted
    assert maintenance.check_active(path.parent) == path
    assert path.read_bytes() == original and not marker.exists() and not journal.exists()


def test_operator_commands_and_v3_application_gate(active, tmp_path, monkeypatch, capsys):
    for command in (["migrate", "--to-version", "3", "--confirm"], ["backup"]):
        monkeypatch.setattr(sys, "argv", ["maintenance", *command, "--data-root", str(active.parent)])
        assert maintenance.main() == 0
    assert lifecycle.inspect_database(active) == 3
    source = managed_fixture(tmp_path / "old", 2)
    bundle = maintenance.create_backup(source.parent)
    args = ["maintenance", "upgrade-and-restore", str(bundle), "--data-root", str(active.parent)]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit):
        maintenance.main()
    monkeypatch.setattr(sys, "argv", [*args, "--confirm-replace-history"])
    assert maintenance.main() == 0
    assert lifecycle.inspect_database(active) == 3
    monkeypatch.setenv("RISKENGINE_DB", str(active))
    monkeypatch.delenv("RISKENGINE_DEMO", raising=False)
    monkeypatch.setenv("RISKENGINE_API_MODE", "legacy-read-only")
    for route in ("/ready", "/api/portfolios", "/api/portfolios/1/holdings", "/api/instruments?q=Legacy"):
        status, _, body = asgi_request(api.app, route)
        assert status == 200 and str(active).encode() not in body, (route, body)
    status, _, body = asgi_request(api.app, "/api/instruments")
    assert status == 503 and b"invalid_catalog_metadata" in body


def test_v3_legacy_writers_fail_closed(tmp_path, monkeypatch):
    from riskengine.db import instruments, prices, streamlit_transactions
    from riskengine.ingestion import market_data, tiingo_data
    from scripts import update_market_prices

    path = managed_fixture(tmp_path / "managed", 3)
    original = path.read_bytes()
    monkeypatch.setenv("RISKENGINE_DB", str(path))
    monkeypatch.setenv("RISKENGINE_WRITE_DATA_ROOT", str(path.parent))
    monkeypatch.setenv("RISKENGINE_ALLOW_TRANSACTION_WRITES", "1")
    monkeypatch.delenv("RISKENGINE_DEMO", raising=False)
    monkeypatch.setattr(market_data, "fetch_prices", lambda *args: pytest.fail("Unexpected provider request"))
    monkeypatch.setattr(tiingo_data, "fetch_tiingo_prices", lambda *args: pytest.fail("Unexpected provider request"))
    args = (path, "ABC", "2026-01-01", "2026-01-02", "Name", "etf", "USD")
    with closing(get_connection(path)) as db:
        with pytest.raises(PermissionError, match="schema 0 or 1"):
            instruments.add_instrument(db, "NEW", "Name", "etf", "USD")
        with pytest.raises(PermissionError, match="schema 0 or 1"):
            prices.add_price(db, 99, "2026-01-01", 1, 1, 1, 1, 1, 0, "tiingo", "test")
    for writer, arguments in ((market_data.ingest_prices, args), (tiingo_data.ingest_tiingo_prices, (*args, "token")),
                              (update_market_prices.update, (path,))):
        with pytest.raises(PermissionError, match="schema 0 or 1"):
            writer(*arguments)
    with pytest.raises(PermissionError, match="disabled"):
        streamlit_transactions.record_streamlit_transaction(path, False, 1, 99, "ABC", "2026-01-01", "BUY", 1, 1)
    assert path.read_bytes() == original
