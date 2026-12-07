"""Managed, offline V5 lifecycle checks using test-owned evidence."""

from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from riskengine.db import lifecycle, maintenance, private_v5
from riskengine.db.application_writes import ApplicationWriteError, ApplicationWrites
from riskengine.db.connection import get_connection
from riskengine.db.evidence_encoding import canonical_request
from riskengine.db.evidence_validation import _observation_facts
from riskengine.db.maintenance_lock import MaintenanceError, application_database_ownership, pending_path
from test_catalog_creation_api import create as register, payload as registration_payload
from test_cash_flow_api import submit
from managed_fixtures import create_v1
from test_database_private_v4 import v3
from test_database_private_v5 import CONTRACT, ENCODINGS, encoded_legacy_fixture, observation, scope, split, validate
from test_local_access import issue_cookie, request, serving
from test_portfolio_management import call
from test_public_v3 import select
from test_public_v4 import xle


OLD_EPOCHS = (b'a' * 16, b'b' * 16)


def evidence(path, count=1):
    with closing(get_connection(path)) as db, db:
        db.execute("INSERT INTO evidence_contract_versions VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)", CONTRACT)
        facts = scope(db)
        for number in range(1, count + 1):
            observation(db, facts, sequence=number, epoch=OLD_EPOCHS[(number - 1) % 2],
                        operation=bytes([number]) * 16, events=(split(),))


def compare(source, target, version, *, changed=False):
    with closing(get_connection(source, read_only=True)) as old, closing(get_connection(target, read_only=True)) as new:
        lifecycle._verify_offline_rows(old, new, version, metadata_changed=changed)
        assert old.execute("PRAGMA encoding").fetchone() == new.execute("PRAGMA encoding").fetchone()


def managed_v4(v3, tmp_path, encoding="UTF-8"):
    fixture = encoded_legacy_fixture(v3, tmp_path / "encoded.db", encoding)
    return lifecycle.adopt_database(fixture, tmp_path / "managed", schema=4)


@pytest.fixture
def v4(v3, tmp_path):
    return managed_v4(v3, tmp_path)


def test_create_backup_and_version_defaults(tmp_path):
    v3 = lifecycle.create_database(tmp_path / "default")
    assert lifecycle.inspect_database(v3) == 3
    v2 = lifecycle.create_database(tmp_path / "v2", schema=2)
    assert lifecycle.inspect_database(lifecycle.adopt_database(v2, tmp_path / "adopted")) == 2
    root = tmp_path / "v5"
    path = lifecycle.create_database(root, schema=5)
    assert lifecycle.inspect_database(path) == 5 and validate(path) == 0
    meta = maintenance._offline_metadata(path)
    assert meta.database_id != meta.active_write_epoch
    archive = maintenance.create_backup(root)
    assert maintenance.verify_backup(archive).schema_version == 5
    with pytest.raises(lifecycle.DatabaseLifecycleError):
        lifecycle.create_database(root, schema=5)
    assert not pending_path(path).exists()


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_managed_encoding_round_trip(v3, tmp_path, encoding, monkeypatch):
    path = managed_v4(v3, tmp_path, encoding)
    root = path.parent
    metadata = maintenance._offline_metadata(path)
    original = path.read_bytes()
    original_xle = xle(path)
    validator = private_v5.validate_private_v5_image
    validations = []

    def check_snapshot(db):
        assert db.in_transaction
        assert [name for _, name, _ in db.execute("PRAGMA database_list")] == ["main"]
        validations.append(True)
        return validator(db)

    monkeypatch.setattr(private_v5, "validate_private_v5_image", check_snapshot)
    migration = maintenance.migrate_database(root, to_version=5)
    with ZipFile(migration.preserved) as safety:
        assert safety.read(lifecycle.DATABASE_NAME) == original
    assert maintenance.verify_backup(migration.preserved).schema_version == 4
    saved_v4 = tmp_path / "original.db"
    saved_v4.write_bytes(original)
    compare(saved_v4, path, 4)
    assert lifecycle.inspect_database(path) == 5 and maintenance._offline_metadata(path) == metadata
    monkeypatch.undo()
    assert validate(path) == 0
    evidence(path, 2)
    assert validate(path) == 2
    historical = path.read_bytes()
    archive = maintenance.create_backup(root)
    info = maintenance.verify_backup(archive)
    assert info.schema_version == 5
    archived = tmp_path / "archived.db"
    with ZipFile(archive) as zipped:
        archived.write_bytes(zipped.read(lifecycle.DATABASE_NAME))
    compare(path, archived, 5)
    assert maintenance._offline_metadata(archived) == metadata and validate(archived) == 2
    with closing(get_connection(archived, read_only=True)) as db:
        stored = _observation_facts(db, 1)
        assert sha256(canonical_request(OLD_EPOCHS[0], b'\x01'*16, 0, **stored)).hexdigest() == (
            "bf999776c114e5f463ef9475ceca37ecb744aec9a6e4f8de5cd570c36cec067b")
    adopted = lifecycle.adopt_database(path, tmp_path / "adopted-v5", schema=5)
    assert path.read_bytes() == historical and validate(adopted) == 2
    adopted_meta = maintenance._offline_metadata(adopted)
    assert adopted_meta.database_id != metadata.database_id and adopted_meta.active_write_epoch != metadata.active_write_epoch
    compare(archived, adopted, 5, changed=True)
    # Use a disposable target with a newer evidence revision.
    displaced = lifecycle.create_database(tmp_path / "displaced", schema=5)
    # Copy an already validated V5 image, then append another synthetic observation.
    shutil.copyfile(adopted, displaced)
    with closing(get_connection(displaced)) as db, db:
        listing, mapping = stored["listing"], stored["mapping"]
        observation(db, (listing, mapping), sequence=3, epoch=adopted_meta.active_write_epoch,
                    operation=b'\x03'*16, events=(split(),))
    assert validate(displaced) == 3
    displaced_bytes = displaced.read_bytes()
    restored = maintenance.restore_backup(archive, displaced.parent)
    with ZipFile(restored.preserved) as safety:
        assert safety.read(lifecycle.DATABASE_NAME) == displaced_bytes
    assert maintenance.verify_backup(restored.preserved).schema_version == 5
    assert validate(displaced) == 2 and path.read_bytes() == historical
    final = maintenance._offline_metadata(displaced)
    assert final.database_id == metadata.database_id
    assert final.active_write_epoch not in (*OLD_EPOCHS, metadata.active_write_epoch, adopted_meta.active_write_epoch)
    compare(archived, displaced, 5, changed=True)
    assert original_xle == xle(path) == xle(archived) == xle(adopted) == xle(displaced) == (5, 10, 500, 50)
    assert validations and not pending_path(displaced).exists()


def test_archive_restores_its_encoding_into_different_encoding(v3, tmp_path):
    source = managed_v4(v3, tmp_path, "UTF-16be")
    maintenance.migrate_database(source.parent, to_version=5)
    evidence(source)
    archive = maintenance.create_backup(source.parent)
    target = lifecycle.create_database(tmp_path / "utf8-target", schema=5)
    with closing(get_connection(target, read_only=True)) as db:
        assert db.execute("PRAGMA encoding").fetchone() == ("UTF-8",)
    maintenance.restore_backup(archive, target.parent)
    compare(source, target, 5, changed=True)
    assert validate(target) == 1


@pytest.mark.parametrize("version", [1, 2, 3, 4])
def test_reject_cross_version_restore_and_adoption(tmp_path, version):
    older = (create_v1(tmp_path / "older") if version == 1
             else lifecycle.create_database(tmp_path / "older", schema=version))
    v5 = lifecycle.create_database(tmp_path / "v5", schema=5)
    prev, current = older.read_bytes(), v5.read_bytes()
    older_archive = maintenance.create_backup(older.parent)
    v5_archive = maintenance.create_backup(v5.parent)
    with pytest.raises(MaintenanceError, match="V5 archive"):
        maintenance.restore_backup(older_archive, v5.parent)
    with pytest.raises(MaintenanceError, match="existing V5 target"):
        maintenance.restore_backup(v5_archive, older.parent)
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="V5 source"):
        lifecycle.adopt_database(older, tmp_path / "invalid", schema=5)
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="explicit schema version 5"):
        lifecycle.adopt_database(v5, tmp_path / "invalid-default")
    if version != 4:
        with pytest.raises(MaintenanceError, match="managed V4"):
            maintenance.migrate_database(older.parent, to_version=5)
    assert (older.read_bytes(), v5.read_bytes()) == (prev, current)
    assert not pending_path(older).exists() and not pending_path(v5).exists()


def test_unversioned_source_requires_existing_upgrade_path(tmp_path):
    root = tmp_path / "legacy"
    root.mkdir()
    path = root / lifecycle.DATABASE_NAME
    with closing(get_connection(path)) as db:
        db.executescript(lifecycle.schema_sql())
    original = path.read_bytes()
    with pytest.raises(MaintenanceError, match="managed schema"):
        maintenance.migrate_database(root, to_version=5)
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="V5 source"):
        lifecycle.adopt_database(path, tmp_path / "dest", schema=5)
    assert path.read_bytes() == original and not pending_path(path).exists()


def test_restore_epoch_collision_includes_displaced_history(v4, tmp_path, monkeypatch):
    maintenance.migrate_database(v4.parent, to_version=5)
    evidence(v4, 2)
    source_meta = maintenance._offline_metadata(v4)
    target = lifecycle.adopt_database(v4, tmp_path / "other", schema=5)
    target_meta = maintenance._offline_metadata(target)
    with closing(get_connection(target)) as db, db:
        listing, mapping = _observation_facts(db, 1)["listing"], _observation_facts(db, 1)["mapping"]
        observation(db, (listing, mapping), sequence=3, epoch=target_meta.active_write_epoch,
                    operation=b'\x03'*16, events=(split(),))
        # A distinct historical evidence-only epoch in the displaced target.
        db.execute("UPDATE database_metadata SET active_write_epoch=?",(b'z'*16,))
    archive = maintenance.create_backup(v4.parent)
    candidates = iter([source_meta.database_id, source_meta.active_write_epoch, b'z'*16,
                       b'r'*16, *OLD_EPOCHS, target_meta.active_write_epoch, b'q'*16])
    monkeypatch.setattr(lifecycle, "uuid4", lambda: SimpleNamespace(bytes=next(candidates)))
    maintenance.restore_backup(archive, target.parent)
    assert maintenance._offline_metadata(target).active_write_epoch == b'q'*16
    compare(v4, target, 5, changed=True)


def test_adoption_epoch_collision_includes_all_receipt_domains(v4, tmp_path, monkeypatch):
    maintenance.migrate_database(v4.parent, to_version=5)
    evidence(v4, 2)
    with closing(get_connection(v4)) as db, db:
        db.execute("UPDATE instrument_catalog_receipts SET write_epoch=?",(b'c'*16,))
    source = maintenance._offline_metadata(v4)
    candidates = iter([source.database_id, b'd'*16, b'd'*16, source.active_write_epoch,
                       b'r'*16, b'c'*16, *OLD_EPOCHS, b'n'*16])
    monkeypatch.setattr(lifecycle, "uuid4", lambda: SimpleNamespace(bytes=next(candidates)))
    adopted = lifecycle.adopt_database(v4, tmp_path / "new", schema=5)
    new = maintenance._offline_metadata(adopted)
    assert (new.database_id, new.active_write_epoch) == (b'd'*16, b'n'*16)
    compare(v4, adopted, 5, changed=True)


def test_corrupt_archive_and_active_backup_rejected(v4, tmp_path):
    maintenance.migrate_database(v4.parent, to_version=5)
    evidence(v4)
    original = v4.read_bytes()
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(original)
    with closing(get_connection(corrupt)) as db, db:
        db.execute("UPDATE evidence_intake_receipts SET fingerprint=zeroblob(32)")
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    bundle = tmp_path / "corrupt.riskbackup"
    with ZipFile(bundle, "w") as archive:
        archive.write(corrupt, lifecycle.DATABASE_NAME)
        archive.writestr(maintenance.MANIFEST, json.dumps(asdict(maintenance._manifest(corrupt, 5))))
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="evidence_fingerprint_mismatch"):
        maintenance.verify_backup(bundle)
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="evidence_fingerprint_mismatch"):
        maintenance.restore_backup(bundle, v4.parent)
    assert v4.read_bytes() == original and not pending_path(v4).exists()
    v4.write_bytes(corrupt.read_bytes())
    with pytest.raises(lifecycle.DatabaseLifecycleError, match="evidence_fingerprint_mismatch"):
        maintenance.create_backup(v4.parent)


@pytest.mark.parametrize("operation", ["migration", "restore"])
@pytest.mark.parametrize("fault", ["semantic", "digest", "identity", "sidecar", "verification", "none"])
def test_v5_final_stage_and_recovery(v4, monkeypatch, operation, fault):
    root = v4.parent
    restoring = operation == "restore"
    if restoring:
        maintenance.migrate_database(root, to_version=5)
        evidence(v4)
        archive = maintenance.create_backup(root)
        perform = lambda: maintenance.restore_backup(archive, root)
    else:
        perform = lambda: maintenance.migrate_database(root, to_version=5)
    before = v4.read_bytes()
    metadata = maintenance._offline_metadata(v4)
    marker = pending_path(v4)
    original_marker = maintenance._write_marker
    digest = maintenance._digest
    original_verify = maintenance.verify_backup
    stage = None

    def verify_backup(bundle):
        nonlocal stage
        result = original_verify(bundle)
        candidates = list(root.glob(f".portfolio-maintenance-*/{lifecycle.DATABASE_NAME}"))
        if candidates:
            stage, = candidates
        return result

    def write_marker(*args, **kwargs):
        original_marker(*args, **kwargs)
        if fault in ("semantic", "digest"):
            with closing(get_connection(stage)) as db, db:
                if fault == "digest":
                    db.execute("UPDATE portfolios SET name='Still valid'")
                elif restoring:
                    db.execute("UPDATE evidence_intake_receipts SET fingerprint=zeroblob(32)")
                else:
                    db.execute("INSERT INTO evidence_contract_versions VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)", CONTRACT)
                if fault == "semantic":
                    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
                    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
                    with pytest.raises(lifecycle.DatabaseLifecycleError, match="evidence"):
                        private_v5.validate_private_v5_image(db)
                else:
                    private_v5.validate_private_v5_image(db)
        elif fault == "identity":
            swapped = stage.with_name("different.db")
            shutil.copyfile(stage, swapped)
            assert digest(stage) == digest(swapped)
            swapped.replace(stage)
        elif fault == "sidecar":
            stage.with_name(stage.name + "-journal").touch()

    def stage_digest(path):
        if fault == "verification" and path == stage and marker.is_file():
            raise OSError("injected final read error")
        return digest(path)

    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "_write_marker", write_marker)
        patch.setattr(maintenance, "_digest", stage_digest)
        patch.setattr(maintenance, "verify_backup", verify_backup)
        if fault == "none":
            result = perform()
        elif fault == "verification":
            with pytest.raises(OSError, match="injected final read error"):
                perform()
        else:
            with pytest.raises(MaintenanceError, match="Staged replacement"):
                perform()
    if fault == "none":
        assert validate(v4) == int(restoring) and not marker.exists()
        assert digest(v4) == result.activated_digest
    else:
        record = json.loads(marker.read_text())
        assert record["schema_transition"] == ([5, 5] if restoring else [4, 5])
        safety = root / "backups" / record["safety_backup"]
        assert original_verify(safety).sha256 == record["previous"]
        with ZipFile(safety) as zipped:
            assert zipped.read(lifecycle.DATABASE_NAME) == before
        assert v4.read_bytes() == before and maintenance._offline_metadata(v4) == metadata
        assert maintenance.check_active(root) == v4 and not marker.exists()
        assert v4.read_bytes() == before


@pytest.mark.parametrize("operation", ["migration", "restore"])
@pytest.mark.parametrize("corrupt", [False, True])
@pytest.mark.parametrize("boundary", ["post-install", "marker-unlink"])
def test_post_install_acknowledges_only_valid_v5(v4, monkeypatch, operation, corrupt, boundary):
    root = v4.parent
    if operation == "restore":
        maintenance.migrate_database(root, to_version=5)
        evidence(v4)
        archive = maintenance.create_backup(root)
        perform = lambda: maintenance.restore_backup(archive, root)
    else:
        perform = lambda: maintenance.migrate_database(root, to_version=5)
    check = maintenance._check_active_projection
    marker = pending_path(v4)

    def interrupted(path, *args):
        if path == v4:
            raise OSError("interrupted after rename")
        return check(path, *args)

    with monkeypatch.context() as patch:
        if boundary == "post-install":
            patch.setattr(maintenance, "_check_active_projection", interrupted)
        else:
            unlink = Path.unlink

            def interrupted_unlink(path, *args, **kwargs):
                if path == marker:
                    raise OSError("interrupted before marker removal")
                return unlink(path, *args, **kwargs)

            patch.setattr(Path, "unlink", interrupted_unlink)
        with pytest.raises(OSError, match="interrupted"):
            perform()
    assert marker.is_file() and lifecycle.inspect_database(v4) == 5
    if corrupt:
        with closing(get_connection(v4)) as db, db:
            if operation == "restore":
                db.execute("UPDATE evidence_intake_receipts SET fingerprint=zeroblob(32)")
            else:
                db.execute("INSERT INTO evidence_contract_versions VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)", CONTRACT)
        data = json.loads(marker.read_text())
        data["expected"] = maintenance._digest(v4)
        marker.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(lifecycle.DatabaseLifecycleError, match="evidence"):
            maintenance.check_active(root)
        assert marker.is_file()
    else:
        assert maintenance.check_active(root) == v4 and not marker.exists()


def test_application_owned_migration_refused(v4):
    before = v4.read_bytes()
    with application_database_ownership(v4):
        with pytest.raises(MaintenanceError):
            maintenance.migrate_database(v4.parent, to_version=5)
    assert v4.read_bytes() == before and not pending_path(v4).exists()


def test_warm_application_v4_context_refuses_v5(v4, tmp_path, monkeypatch):
    v5 = lifecycle.create_database(tmp_path / "v5", schema=5)
    select(v4, monkeypatch)
    replacement = v4.with_name("replacement.db")
    shutil.copyfile(v5, replacement)
    before = replacement.read_bytes()
    metadata = maintenance._offline_metadata(v4)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        status, _, listing = call(port, cookie)
        assert request(port, "/ready")[0] == 200 and status == 200
        headers = {"X-RiskEngine-Database-Context": listing["context"],
                   "X-RiskEngine-Database-Id": metadata.database_id.hex(),
                   "X-RiskEngine-Write-Epoch": metadata.active_write_epoch.hex()}
        operation = "00"*15 + "01"
        receipt_paths = ("/api/portfolios/1/cash-flows/operations/" + operation,
                         "/api/instruments/operations/" + operation)
        assert all(call(port, cookie, path, **headers)[0] == 200 for path in receipt_paths)
        replacement.replace(v4)
        assert request(port, "/ready")[0] == 503 and call(port, cookie)[0] == 503
        assert all(call(port, cookie, path, **headers)[0] in (403, 409, 503) for path in receipt_paths)
        binding = dict(context=listing["context"], database_id=metadata.database_id.hex(),
                       write_epoch=metadata.active_write_epoch.hex())
        receipt_key = int.from_bytes(b'o' * 16, "big")
        assert submit(port, cookie, binding, key=receipt_key, amount="2000")[0] in (403, 409, 503)
        catalog_request = registration_payload(binding, key=receipt_key, display_symbol="ABC", name="Asset")
        assert register(port, cookie, catalog_request)[0] in (403, 409, 503)
    authority = ApplicationWrites(v4, "override", protected=True, data_root=str(v4.parent))
    with pytest.raises(ApplicationWriteError), authority.connect():
        pytest.fail("ordinary writer accepted V5")
    identity = authority._identity(v4)
    for acquire in (authority._connect_receipts, authority._connect_catalog, authority._connect_portfolios):
        with pytest.raises(ApplicationWriteError), acquire(identity):
            pytest.fail("application grant accepted V5")
    assert v4.read_bytes() == before
