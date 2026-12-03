from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
import shutil
from zipfile import ZipFile

import pytest

from riskengine.db import lifecycle, maintenance
from riskengine.db.application_writes import ApplicationWriteError, ApplicationWrites
from riskengine.db.connection import get_connection
from riskengine.db.maintenance_lock import MaintenanceError, pending_path
from riskengine.db.transactions import get_cost_basis, get_positions
from test_benchmark import golden_spy_db
from test_cash_flow_api import availability, lookup, submit
from test_catalog_creation_api import available as catalog_available, create as register, payload as registration_payload
from test_catalog_creation_api import status as catalog_status
from test_database_private_v4 import populate
from test_golden_portfolio import golden_db
from test_local_access import issue_cookie, serving
from test_portfolio_management import call
from test_portfolio_management_parity import snapshot
from test_public_v3 import select


def xle(path):
    with closing(get_connection(path, read_only=True)) as db:
        basis = get_cost_basis(db, 1, "2025-12-05").iloc[0]
        return (get_positions(db, 1, "2025-12-04").iloc[0]["quantity"],
                get_positions(db, 1, "2025-12-05").iloc[0]["quantity"],
                basis["total_cost"], basis["average_cost"])


@pytest.fixture
def legacy(tmp_path):
    root = tmp_path / "legacy"
    path = lifecycle.create_database(root)
    populate(path, ((19, 1, "2025-12-05", 2.0),))
    return path


def test_managed_migration_backup_restore_and_adoption(legacy, tmp_path):
    expected = (5, 10, 500, 50)
    baseline = maintenance._offline_metadata(legacy)
    assert xle(legacy) == expected
    old_bytes = legacy.read_bytes()
    result = maintenance.migrate_database(legacy.parent, to_version=4)
    assert lifecycle.inspect_database(legacy) == 4 and xle(legacy) == expected
    assert maintenance._offline_metadata(legacy) == baseline
    assert maintenance.verify_backup(result.preserved).schema_version == 3
    with ZipFile(result.preserved) as archive:
        assert archive.read(lifecycle.DATABASE_NAME) == old_bytes
    backup = maintenance.create_backup(legacy.parent)
    assert maintenance.verify_backup(backup).schema_version == 4
    maintenance.restore_backup(backup, legacy.parent)
    restored = maintenance._offline_metadata(legacy)
    assert restored.database_id == baseline.database_id and restored.active_write_epoch != baseline.active_write_epoch
    assert xle(legacy) == expected
    before = legacy.read_bytes()
    adopted = lifecycle.adopt_database(legacy, tmp_path / "adopted", schema=4)
    assert xle(adopted) == expected and legacy.read_bytes() == before
    assert maintenance._offline_metadata(adopted).database_id != restored.database_id
    assert maintenance._offline_metadata(adopted).active_write_epoch != restored.active_write_epoch
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="explicit schema version 4"):
        lifecycle.adopt_database(legacy, tmp_path / "no-downgrade")


@pytest.mark.parametrize("source_version", [1, 2, 3])
def test_older_to_v4_requires_explicit_upgrade(tmp_path, legacy, source_version):
    if source_version == 3:
        source = legacy
    else:
        from test_database_maintenance_v3 import managed_fixture

        source = managed_fixture(tmp_path / "source", source_version)
    target = lifecycle.create_database(tmp_path / "target", schema=4)
    assert lifecycle.inspect_database(target) == 4
    source_before, before = source.read_bytes(), target.read_bytes()
    backup = maintenance.create_backup(source.parent)
    displaced = maintenance._offline_metadata(target)
    with pytest.raises(MaintenanceError, match="explicit upgrade"):
        maintenance.restore_backup(backup, target.parent)
    assert target.read_bytes() == before
    maintenance.restore_backup(backup, target.parent, upgrade_to_v4=True)
    restored = maintenance._offline_metadata(target)
    assert restored.active_write_epoch != displaced.active_write_epoch
    if source_version >= 2:
        previous = maintenance._offline_metadata(source)
        assert restored.database_id == previous.database_id
        assert restored.active_write_epoch != previous.active_write_epoch
    else:
        assert restored.database_id != displaced.database_id
    assert lifecycle.inspect_database(target) == 4 and source.read_bytes() == source_before
    if source_version == 3:
        assert xle(target) == (5, 10, 500, 50)
    adopted = lifecycle.adopt_database(source, tmp_path / "new", schema=4)
    assert lifecycle.inspect_database(adopted) == 4 and source.read_bytes() == source_before


def test_v4_archive_refuses_older_target_and_semantic_corruption(tmp_path, legacy):
    maintenance.migrate_database(legacy.parent, to_version=4)
    backup = maintenance.create_backup(legacy.parent)
    older = lifecycle.create_database(tmp_path / "older")
    before = older.read_bytes()
    with pytest.raises(MaintenanceError, match="V4 backup requires"):
        maintenance.restore_backup(backup, older.parent)
    assert older.read_bytes() == before
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(legacy.read_bytes())
    with closing(get_connection(corrupt)) as db, db:
        db.execute("UPDATE corporate_action_legacy_members SET ratio_bits=zeroblob(8)")
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    bundle = tmp_path / "corrupt.riskbackup"
    with ZipFile(bundle, "w") as zipped:
        zipped.write(corrupt, lifecycle.DATABASE_NAME)
        zipped.writestr(maintenance.MANIFEST, json.dumps(asdict(maintenance._manifest(corrupt, 4))))
    before = legacy.read_bytes()
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="accepted legacy member"):
        maintenance.verify_backup(bundle)
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="accepted legacy member"):
        maintenance.restore_backup(bundle, legacy.parent)
    assert legacy.read_bytes() == before


@pytest.mark.parametrize("operation", ["migration", "restore"])
@pytest.mark.parametrize("phase", ["backup", "stage", "before_replace", "after_replace", "unlink"])
def test_interrupted_v4_replacement(legacy, monkeypatch, operation, phase):
    root = legacy.parent
    if operation == "restore":
        maintenance.migrate_database(root, to_version=4)
        backup = maintenance.create_backup(root)
        perform = lambda: maintenance.restore_backup(backup, root)
    else:
        perform = lambda: maintenance.migrate_database(root, to_version=4)
    before = legacy.read_bytes()
    marker = pending_path(legacy)

    def fail(*_args, **_kwargs):
        raise OSError("injected interruption")

    with monkeypatch.context() as patch:
        if phase == "backup":
            patch.setattr(maintenance, "_backup", fail)
        elif phase == "stage":
            patch.setattr(maintenance, "_verify_restored_rows", fail)
        elif phase == "before_replace":
            patch.setattr(maintenance.os, "replace", fail)
        elif phase == "after_replace":
            def check(path, *args):
                if path == legacy:
                    fail()
                return original(path, *args)
            original = maintenance._check_active_v4
            patch.setattr(maintenance, "_check_active_v4", check)
        else:
            unlink = Path.unlink
            def interrupt(path, *args, **kwargs):
                if path == marker:
                    fail()
                return unlink(path, *args, **kwargs)
            patch.setattr(Path, "unlink", interrupt)
        with pytest.raises(OSError, match="injected interruption"):
            perform()
    if phase in ("backup", "stage", "before_replace"):
        assert legacy.read_bytes() == before
    else:
        assert legacy.read_bytes() != before and lifecycle.inspect_database(legacy) == 4
    if phase in ("before_replace", "after_replace", "unlink"):
        assert marker.is_file()
        maintenance.check_active(root)
    assert not marker.exists() and xle(legacy) == (5, 10, 500, 50)


@pytest.mark.parametrize("operation", ["migration", "restore"])
@pytest.mark.parametrize("fault", ["semantic", "digest", "identity", "sidecar", "verification", "none"])
def test_final_v4_staged_image_check(legacy, monkeypatch, operation, fault):
    root = legacy.parent
    if operation == "restore":
        maintenance.migrate_database(root, to_version=4)
        archive = maintenance.create_backup(root)
        perform = lambda: maintenance.restore_backup(archive, root)
    else:
        perform = lambda: maintenance.migrate_database(root, to_version=4)

    marker = pending_path(legacy)
    before = legacy.read_bytes()
    metadata = maintenance._offline_metadata(legacy)
    version = lifecycle.inspect_database(legacy)
    original_verify = maintenance.verify_backup
    original_marker = maintenance._write_marker
    original_digest = maintenance._digest
    staged = None
    safety = None

    def verify(bundle):
        nonlocal staged, safety
        info = original_verify(bundle)
        candidates = list(root.glob(f".portfolio-maintenance-*/{lifecycle.DATABASE_NAME}"))
        if candidates:
            staged, = candidates
            safety = bundle
            if fault == "semantic":
                with closing(get_connection(staged)) as db:
                    with db:
                        db.execute("UPDATE corporate_action_legacy_members SET ratio_bits=zeroblob(8)")
                    assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
                    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
                    with pytest.raises(lifecycle.DatabaseLifecycleError, match="accepted legacy member"):
                        lifecycle.validate_offline_image(db)
        return info

    def write_marker(*args, **kwargs):
        original_marker(*args, **kwargs)
        assert staged is not None
        if fault == "digest":
            with closing(get_connection(staged)) as db:
                with db:
                    db.execute("UPDATE portfolios SET name='Still a valid portfolio'")
                assert lifecycle.validate_offline_image(db) == 4
        elif fault == "identity":
            copy = staged.with_name("different-file.db")
            shutil.copyfile(staged, copy)
            assert original_digest(staged) == original_digest(copy)
            assert ApplicationWrites._identity(staged) != ApplicationWrites._identity(copy)
            copy.replace(staged)
        elif fault == "sidecar":
            staged.with_name(staged.name + "-journal").touch()

    def digest(path):
        if fault == "verification" and path == staged and marker.is_file():
            raise OSError("injected final verification failure")
        return original_digest(path)

    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "verify_backup", verify)
        patch.setattr(maintenance, "_write_marker", write_marker)
        patch.setattr(maintenance, "_digest", digest)
        if fault == "none":
            result = perform()
        elif fault == "verification":
            with pytest.raises(OSError, match="injected final verification failure"):
                perform()
        else:
            with pytest.raises(MaintenanceError, match="Staged replacement"):
                perform()

    verified = original_verify(safety)
    assert verified.schema_version == version
    with ZipFile(safety) as bundle:
        assert bundle.read(lifecycle.DATABASE_NAME) == before
    if fault == "none":
        assert lifecycle.inspect_database(legacy) == 4
        assert original_digest(legacy) == result.activated_digest
        installed = maintenance._offline_metadata(legacy)
        assert installed.database_id == metadata.database_id
        assert (installed.active_write_epoch == metadata.active_write_epoch) == (operation == "migration")
        assert not marker.exists() and not staged.parent.exists()
    else:
        assert legacy.read_bytes() == before
        assert maintenance._offline_metadata(legacy) == metadata
        assert lifecycle.inspect_database(legacy) == version
        assert marker.is_file() and staged.parent.is_dir()
        assert maintenance.check_active(root) == legacy
        assert not marker.exists() and legacy.read_bytes() == before
    assert xle(legacy) == (5, 10, 500, 50)


def test_v4_read_parity_and_valid_context_write_refusal(golden_spy_db, tmp_path, monkeypatch):
    source, _ = golden_spy_db
    root = tmp_path / "managed"
    path = lifecycle.adopt_database(Path(source.execute("PRAGMA database_list").fetchone()[2]), root, schema=3)
    select(path, monkeypatch)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        old_catalog = catalog_available(port, cookie)
        registration_request = registration_payload(old_catalog, key=23)
        registered = register(port, cookie, registration_request)
        assert registered[0] == 200
        old_binding = availability(port, cookie)[2]["binding"]
        deposit = submit(port, cookie, old_binding, amount="100", kind="deposit", key=22)
        assert deposit[0] == 200
        before = snapshot(port, cookie)
        catalog = call(port, cookie, "/api/instruments")[2]["instruments"]
    old_identity = ApplicationWrites._identity(path)
    maintenance.migrate_database(root, to_version=4)
    after = path.read_bytes()
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        assert snapshot(port, cookie) == before
        directories = call(port, cookie, "/api/portfolios")[2]
        cash = availability(port, cookie)[2]
        instruments = call(port, cookie, "/api/instruments")[2]
        registration = call(port, cookie, "/api/instruments/creation/availability")[2]
        assert not cash["available"] and cash["reason"] == "read_only"
        assert not registration["available"] and registration["schema_version"] == 4
        assert instruments["instruments"] == catalog
        assert call(port, cookie, "/api/instruments/" + registered[2]["instrument_id"])[0] == 200
        assert directories["write_availability"] == "unavailable" and not directories["management_configured"]
        assert call(port, cookie, "/api/portfolios/mutations", "POST",
                    {"context": directories["context"], "target": None, "name": "Refused", "currency": "USD"})[0] == 403
        assert submit(port, cookie, old_binding, amount="100", kind="deposit", key=22)[0] >= 400
        binding = dict(old_binding, context=instruments["context"])
        assert lookup(port, cookie, binding, key=22)[2] == deposit[2]
        assert submit(port, cookie, binding, amount="100", kind="deposit", key=22)[0] >= 400
        assert submit(port, cookie, binding, amount="1", kind="withdrawal", key=24)[0] >= 400
        current_catalog = dict(old_catalog, context=instruments["context"])
        assert catalog_status(port, cookie, current_catalog, key=23)[2] == registered[2]
        assert register(port, cookie, dict(registration_request, context=instruments["context"]))[0] >= 400
    writes = ApplicationWrites(path, "override", protected=True, data_root=str(root))
    with pytest.raises(ApplicationWriteError, match="file_identity"), writes.connect(expected_identity=old_identity):
        pytest.fail("V3 physical identity was reused")
    assert path.read_bytes() == after


@pytest.mark.parametrize("damaged", [True, False])
def test_v4_migration_rejects_bad_legacy_fact_or_changed_physical_image(legacy, monkeypatch, damaged):
    if damaged:
        with closing(get_connection(legacy)) as db, db:
            db.execute("UPDATE corporate_actions SET ratio='invalid'")
    before = legacy.read_bytes()
    if not damaged:
        # Replace with identical contents, keeping the original file alive so its identity cannot be reused.
        transform = maintenance._stage_v4_copy
        def moved(source, destination):
            transform(source, destination)
            original = legacy.with_name("old-physical.db")
            legacy.rename(original)
            legacy.write_bytes(original.read_bytes())
        monkeypatch.setattr(maintenance, "_stage_v4_copy", moved)
    expected = "finite positive binary64" if damaged else "changed before replacement"
    with pytest.raises(lifecycle.DatabaseLifecycleError, match=expected):
        maintenance.migrate_database(legacy.parent, to_version=4)
    assert legacy.read_bytes() == before and not pending_path(legacy).exists()
