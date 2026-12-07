"""Back up, restore, migrate and explicitly recover managed portfolio databases."""

import argparse
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
from typing import TypeVar
from uuid import uuid4
from zipfile import BadZipFile, ZIP_STORED, ZipFile

from riskengine.db.application_writes import ApplicationWriteError, ApplicationWrites, _closing
from riskengine.db.connection import get_connection
from riskengine.db.lifecycle import (
    CATALOG_READ_VERSIONS, CATALOG_SCHEMA_VERSION, DATABASE_NAME, MANAGED_TARGET_VERSIONS,
    PRIVATE_EVIDENCE_SCHEMA_VERSION, PRIVATE_PROJECTION_SCHEMA_VERSION, RECEIPT_READ_VERSIONS,
    RECEIPT_SCHEMA_VERSION, SCHEMA_VERSION,
    DatabaseLifecycleError, DatabaseMetadata, _copy_snapshot, _prepare_v2_staged_image,
    _prepare_v3_staged_image, _print_cli, _provisioning_file, _read_snapshot, _fresh_database_id, _fresh_epoch, _epoch_in_receipts,
    _verify_new_catalog, _verify_offline_rows, _verify_v3_preservation, managed_database_path,
    read_database_metadata, validate_offline_image, validate_v3_image,
    _finalize_database, _stage_v4_copy, _stage_v5_copy,
)
from riskengine.db.maintenance_lock import MaintenanceError, database_ownership, exists, pending_path, sidecars


FORMAT_VERSION = 1
MANIFEST = "manifest.json"
MANAGED_VERSIONS = (SCHEMA_VERSION, *MANAGED_TARGET_VERSIONS)
_VERSIONED_MAINTENANCE = (*CATALOG_READ_VERSIONS, PRIVATE_EVIDENCE_SCHEMA_VERSION)


@dataclass(frozen=True)
class BackupInfo:
    format_version: int
    created_utc: str
    schema_version: int
    size: int
    sha256: str


@dataclass(frozen=True)
class MaintenanceResult:
    database: Path
    preserved: Path
    source_digest: str | None = None
    safety_backup_digest: str | None = None
    activated_digest: str | None = None


_Result = TypeVar("_Result", Path, MaintenanceResult)


def _owned_operation(
    database: Path, run: Callable[[], _Result], *, exclusive: bool, allow_pending: bool = False,
) -> _Result:
    completed = None
    try:
        with database_ownership(database, exclusive=exclusive, allow_pending=allow_pending):
            completed = run()
            return completed
    except BaseException as error:
        if isinstance(completed, MaintenanceResult):
            error.add_note(
                f"Active database verified at {completed.database}. Preserved files at {completed.preserved}. "
                "Ownership cleanup did not finish."
            )
        elif completed is not None:
            error.add_note(f"Operation completed and verified at {completed}. Ownership cleanup did not finish.")
        raise


def _digest(path: Path) -> str:
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def _validate_managed(connection: sqlite3.Connection) -> int:
    version = validate_offline_image(connection)
    if version not in MANAGED_VERSIONS:
        raise MaintenanceError("Expected a managed schema version. Use lifecycle adoption for a legacy database.")
    return version


def _standalone(path: Path, *, archived: bool = False, private_v3: bool = False) -> int:
    ApplicationWrites._identity(path)
    if sidecars(path):
        raise MaintenanceError("SQLite sidecars are present. Close all SQLite users and resolve the sidecars through SQLite before retrying. Keep the files together.")
    if archived:
        # The read/write format bytes precede the schema and indicate whether
        # the image can depend on a WAL, even when opened as immutable.
        with path.open("rb") as image:
            header = image.read(20)
        if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
            raise MaintenanceError("Expected a standalone rollback-journal database image in the backup.")
    # Only for an operation-owned or exclusively held file with no sidecars.
    # Immutable access avoids creating WAL/SHM while inspecting clean WAL headers.
    with _closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        connection.execute("BEGIN")
        if private_v3:
            validate_v3_image(connection)
            return CATALOG_SCHEMA_VERSION
        return _validate_managed(connection)


@contextmanager
def _workspace(parent: Path | None = None, *, preserve_on_marker: Path | None = None) -> Iterator[Path]:
    owned = Path(tempfile.mkdtemp(prefix=".portfolio-maintenance-", dir=parent))
    primary = None
    try:
        yield owned
    except BaseException as error:
        primary = error
        raise
    finally:
        if primary is not None and preserve_on_marker is not None and os.path.lexists(preserve_on_marker):
            primary.add_note(f"Staging evidence retained at {owned}.")
        else:
            try:
                shutil.rmtree(owned)
            except OSError as cleanup:
                message = f"Temporary artifacts retained at {owned}."
                if primary is None:
                    raise MaintenanceError(message) from cleanup
                primary.add_note(message)


def _artifact_directory(database: Path, name: str, *, create: bool = True) -> Path:
    directory = database.parent / name
    if create:
        directory.mkdir(exist_ok=True)
    if directory.resolve() != directory or (
        getattr(directory.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise MaintenanceError("Maintenance storage is a filesystem alias.")
    return directory


def _managed_target(data_root: Path | None) -> Path:
    database = managed_database_path(data_root)
    ApplicationWrites._identity(database)
    return database


def _bundle_name(kind: str) -> str:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{kind}-{timestamp}-{uuid4().hex}.riskbackup"


def _manifest(database: Path, version: int) -> BackupInfo:
    return BackupInfo(
        FORMAT_VERSION, datetime.now(timezone.utc).isoformat(), version,
        database.stat().st_size, _digest(database),
    )


def _extract_backup(bundle: Path, destination: Path) -> BackupInfo:
    bundle = bundle.absolute()
    try:
        identity = ApplicationWrites._identity(bundle)
    except ApplicationWriteError as error:
        if error.reason == "missing_target":
            raise MaintenanceError("Backup bundle does not exist. Check the supplied bundle path.") from error
        raise
    try:
        with bundle.open("rb") as source, ZipFile(source) as archive:
            if sorted(archive.namelist()) != sorted((MANIFEST, DATABASE_NAME)):
                raise MaintenanceError("Expected a complete application backup bundle.")
            entries = (archive.getinfo(MANIFEST), archive.getinfo(DATABASE_NAME))
            if any(entry.compress_type != ZIP_STORED for entry in entries) or entries[0].file_size > 4096:
                raise MaintenanceError("Unsupported backup container.")
            try:
                info = BackupInfo(**json.loads(archive.read(MANIFEST)))
                timestamp = datetime.fromisoformat(info.created_utc)
                if (
                    type(info.format_version) is not int or info.format_version != FORMAT_VERSION
                    or type(info.schema_version) is not int or info.schema_version not in MANAGED_VERSIONS
                    or timestamp.utcoffset() != timezone.utc.utcoffset(None)
                    or type(info.size) is not int or info.size <= 0 or entries[1].file_size != info.size
                    or not _valid_digest(info.sha256)
                ):
                    raise ValueError("Invalid manifest values")
            except (TypeError, ValueError) as error:
                raise MaintenanceError("Unsupported or invalid backup manifest.") from error
            with archive.open(DATABASE_NAME) as archived_db, destination.open("xb") as output:
                shutil.copyfileobj(archived_db, output)
    except FileNotFoundError as error:
        raise MaintenanceError("Backup bundle or verification workspace became unavailable.") from error
    except (BadZipFile, EOFError, RuntimeError) as error:
        raise MaintenanceError("Backup bundle is incomplete, unreadable or corrupt.") from error
    if ApplicationWrites._identity(bundle) != identity:
        raise MaintenanceError("Backup source changed during verification.")
    if destination.stat().st_size != info.size or _digest(destination) != info.sha256:
        raise MaintenanceError("Backup size or SHA-256 digest does not match the manifest.")
    if _standalone(destination, archived=True) != info.schema_version:
        raise MaintenanceError("Backup database schema version does not match the manifest.")
    return info


def _valid_digest(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def verify_backup(bundle: Path) -> BackupInfo:
    """Verify a standalone bundle in disposable storage."""
    with _workspace() as work:
        return _extract_backup(Path(bundle), work / DATABASE_NAME)


def _backup(database: Path, kind: str, *, offline: bool = False) -> Path:
    identity = ApplicationWrites._identity(database)
    directory = _artifact_directory(database, "backups")
    bundle = directory / _bundle_name(kind)
    with _provisioning_file(bundle) as pending:
        with _workspace(directory) as work:
            snapshot = work / DATABASE_NAME
            try:
                if offline:
                    # Caller holds exclusive ownership; checkpointed main bytes include all commits.
                    _standalone(database)
                    shutil.copyfile(database, snapshot)
                else:
                    with _read_snapshot(database) as source:
                        _validate_managed(source)
                        with _closing(get_connection(snapshot)) as output:
                            _copy_snapshot(source, output)
            except sqlite3.Error as error:
                if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_READONLY_ROLLBACK:
                    raise MaintenanceError("Rollback journal recovery is required. Stop the application and use recover.") from error
                raise
            if ApplicationWrites._identity(database) != identity:
                raise MaintenanceError("Managed database changed during backup.")
            # Normalize the snapshot's journal mode without altering its schema or metadata.
            with _closing(get_connection(snapshot)) as output:
                if output.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                    raise MaintenanceError("Could not finalize a standalone backup image.")
            info = _manifest(snapshot, _standalone(snapshot, archived=True))
            with ZipFile(pending, "w", compression=ZIP_STORED) as archive:
                archive.writestr(MANIFEST, json.dumps(asdict(info)))
                archive.write(snapshot, DATABASE_NAME)
            if _extract_backup(pending, work / "verification.db") != info:
                raise MaintenanceError("Verified backup metadata changed before publication.")
        if directory.resolve() != directory:
            raise MaintenanceError("Backup directory changed before publication.")
    return bundle


def create_backup(data_root: Path | None = None) -> Path:
    """Publish a verified online snapshot of an explicitly selected managed location."""
    database = _managed_target(data_root)
    return _owned_operation(database, lambda: _backup(database, "backup"), exclusive=False)


def _write_marker(
    database: Path, previous: str | None, expected: str, *,
    source_digest: str | None = None, safety_backup_digest: str | None = None,
    transition: tuple[int, int, str] | None = None,
    restore_evidence: dict | None = None, recovery_evidence: dict | None = None,
) -> None:
    marker = {"previous": previous, "expected": expected}
    if source_digest is not None:
        marker.update(source_digest=source_digest, safety_backup_digest=safety_backup_digest)
    if transition is not None:
        previous_version, target_version, backup_name = transition
        marker.update(schema_transition=[previous_version, target_version], safety_backup=backup_name)
    if restore_evidence is not None:
        marker["restore_evidence"] = restore_evidence
    if recovery_evidence is not None:
        marker["recovery_evidence"] = recovery_evidence
    with pending_path(database).open("x", encoding="utf-8") as stream:
        json.dump(marker, stream)
        stream.flush()
        os.fsync(stream.fileno())


def _check_active(database: Path, expected: str) -> None:
    _standalone(database)
    if _digest(database) != expected:
        raise MaintenanceError("Active database differs from the expected database. Keep all preservation artifacts.")


def _activate_replacement(database: Path, replacement: Path, previous: str, expected: str,
                          source_digest: str, safety_digest: str, *, replacement_identity: tuple[int, int],
                          transition: tuple[int, int, str] | None = None,
                          restore_evidence: dict | None = None) -> None:
    _write_marker(database, previous, expected, source_digest=source_digest, safety_backup_digest=safety_digest,
                  transition=transition, restore_evidence=restore_evidence)
    # Check after writing the marker. On rejection it still describes the
    # original active image, and recovery can verify the retained evidence.
    if (ApplicationWrites._identity(replacement) != replacement_identity or sidecars(replacement)
            or _digest(replacement) != expected
            or ApplicationWrites._identity(replacement) != replacement_identity or sidecars(replacement)):
        raise MaintenanceError("Staged replacement changed before installation. Keep all preservation artifacts.")
    # Same-volume replace after every SQLite handle on both images has closed.
    os.replace(replacement, database)


def _offline_metadata(path: Path) -> DatabaseMetadata:
    with _closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        return read_database_metadata(connection)


def _check_active_v3(database: Path, expected: str, metadata: DatabaseMetadata) -> None:
    _standalone(database, archived=True, private_v3=True)
    if _offline_metadata(database) != metadata or _digest(database) != expected:
        raise MaintenanceError("Active V3 image differs from the verified replacement. Keep all preservation artifacts.")


def _migrate_v2_to_v3(data_root: Path) -> MaintenanceResult:
    """Private offline migration. The operator command and V3 lifecycle gates remain unchanged."""
    database = _managed_target(data_root)

    def migrate() -> MaintenanceResult:
        identity = ApplicationWrites._identity(database)
        if _standalone(database, archived=True) != RECEIPT_SCHEMA_VERSION:
            raise MaintenanceError("Private V3 migration requires a standalone managed V2 database.")
        previous = _digest(database)
        metadata = _offline_metadata(database)
        preserved = _backup(database, "pre-migration", offline=True)
        try:
            safety = verify_backup(preserved)
            if safety.schema_version != RECEIPT_SCHEMA_VERSION or safety.sha256 != previous:
                raise MaintenanceError("Verified V2 backup does not match the accepted source image.")
            with _workspace(database.parent, preserve_on_marker=pending_path(database)) as work:
                source = work / "verified-v2.db"
                replacement = work / DATABASE_NAME
                if _extract_backup(preserved, source) != safety or _offline_metadata(source) != metadata:
                    raise MaintenanceError("Verified V2 backup identity changed before staging.")
                with source.open("rb") as original, replacement.open("xb") as stage:
                    shutil.copyfileobj(original, stage)
                with _closing(get_connection(replacement)) as staged:
                    _prepare_v3_staged_image(staged)
                replacement_identity = ApplicationWrites._identity(replacement)
                _standalone(replacement, archived=True, private_v3=True)
                with _closing(get_connection(source, read_only=True)) as original, \
                     _closing(get_connection(replacement, read_only=True)) as staged:
                    _verify_v3_preservation(original, staged)
                expected = _digest(replacement)
                if verify_backup(preserved) != safety:
                    raise MaintenanceError("Verified V2 backup changed before activation.")
                if (ApplicationWrites._identity(database) != identity or sidecars(database)
                        or _digest(database) != previous or _offline_metadata(database) != metadata):
                    raise MaintenanceError("Managed V2 source changed before activation.")
                _activate_replacement(database, replacement, previous, expected, previous, safety.sha256,
                                      replacement_identity=replacement_identity,
                                      transition=(RECEIPT_SCHEMA_VERSION, CATALOG_SCHEMA_VERSION, preserved.name))
                _check_active_v3(database, expected, metadata)
                pending_path(database).unlink()
        except BaseException as error:
            error.add_note(f"Pre-migration backup retained at {preserved}. Keep the active image and maintenance evidence.")
            raise
        return MaintenanceResult(database, preserved, previous, safety.sha256, expected)

    return _owned_operation(database, migrate, exclusive=True)


def _rotate_staged_epoch(replacement: Path, displaced: DatabaseMetadata | None, *, fresh_identity: bool = False,
                         displaced_path: Path | None = None) -> DatabaseMetadata:
    displaced_snapshot = _read_snapshot(displaced_path) if displaced_path is not None else nullcontext()
    with displaced_snapshot as history, _closing(get_connection(replacement)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        metadata = read_database_metadata(connection)
        version = validate_offline_image(connection)
        database_id = metadata.database_id
        if fresh_identity and displaced is not None and database_id == displaced.database_id:
            database_id = _fresh_database_id(displaced.database_id)
        epoch = _fresh_epoch(connection, version, database_id, displaced.active_write_epoch if displaced else None,
                             metadata.active_write_epoch, displaced=history)
        connection.execute("UPDATE database_metadata SET database_id=?, active_write_epoch=? WHERE singleton=1",
                           (database_id, epoch))
        return DatabaseMetadata(database_id, epoch)


def _check_active_v4(database: Path, expected: str, metadata: DatabaseMetadata) -> None:
    _check_active_projection(database, expected, metadata, PRIVATE_PROJECTION_SCHEMA_VERSION)


def _check_active_projection(database: Path, expected: str, metadata: DatabaseMetadata, version: int) -> None:
    if (_standalone(database, archived=True) != version
            or _offline_metadata(database) != metadata or _digest(database) != expected):
        raise MaintenanceError(f"Active V{version} image differs from the verified replacement.")


def _replace_projection_locked(database: Path, bundle: Path | None, *, target_version: int,
                               upgrade: bool = False) -> MaintenanceResult:
    migrating = bundle is None
    evidence_version = target_version == PRIVATE_EVIDENCE_SCHEMA_VERSION
    previous_version = PRIVATE_PROJECTION_SCHEMA_VERSION if evidence_version else CATALOG_SCHEMA_VERSION
    required = previous_version if migrating else target_version
    identity = ApplicationWrites._identity(database)
    if _standalone(database, archived=True) != required:
        operation = "migration" if migrating else "restore"
        raise MaintenanceError(f"V{target_version} {operation} requires a managed V{required} active image.")
    previous = _digest(database)
    displaced = _offline_metadata(database)
    preserved = None
    try:
        with _workspace(database.parent, preserve_on_marker=pending_path(database)) as work:
            source = work / "restore-source.db"
            replacement = work / DATABASE_NAME
            if not migrating:
                info = _extract_backup(bundle, source)
                if evidence_version and info.schema_version != target_version:
                    raise MaintenanceError("V5 restore requires a V5 archive.")
                if not evidence_version and info.schema_version == PRIVATE_EVIDENCE_SCHEMA_VERSION:
                    raise MaintenanceError("A V5 backup requires an existing V5 target.")
                if not evidence_version and (info.schema_version != required) != upgrade:
                    raise MaintenanceError("Use explicit upgrade-and-restore for an older V4 restore source.")
            preserved = _backup(database, "pre-migration" if migrating else "pre-restore", offline=True)
            safety = verify_backup(preserved)
            if safety.schema_version != required or safety.sha256 != previous:
                raise MaintenanceError("Verified safety backup differs from the accepted active image.")
            if migrating and _extract_backup(preserved, source) != safety:
                raise MaintenanceError("Verified migration source changed before staging.")
            if migrating:
                info = safety
            if info.schema_version == target_version:
                shutil.copyfile(source, replacement)
            elif evidence_version:
                _stage_v5_copy(source, replacement)
            else:
                intermediate = work / "staged-v3.db"
                shutil.copyfile(source, intermediate)
                _finalize_database(intermediate, CATALOG_SCHEMA_VERSION, rotate_identity=False)
                _stage_v4_copy(intermediate, replacement)
            metadata = displaced if migrating else _rotate_staged_epoch(
                replacement, displaced, fresh_identity=info.schema_version == SCHEMA_VERSION,
                displaced_path=database if evidence_version else None,
            )
            _verify_restored_rows(source, replacement, info.schema_version, target_version,
                                  metadata_changed=not migrating)
            replacement_identity = ApplicationWrites._identity(replacement)
            expected = _digest(replacement)
            if evidence_version:
                _check_active_projection(replacement, expected, metadata, target_version)
            else:
                _check_active_v4(replacement, expected, metadata)
            if (verify_backup(preserved) != safety or _digest(source) != info.sha256
                    or ApplicationWrites._identity(database) != identity or sidecars(database)
                    or _digest(database) != previous):
                raise MaintenanceError("Active image or verified maintenance evidence changed before replacement.")
            evidence = None if migrating else {
                "workspace": work.name, "source_version": info.schema_version,
                "database_id": metadata.database_id.hex(), "epoch": metadata.active_write_epoch.hex(),
            }
            _activate_replacement(database, replacement, previous, expected, info.sha256, safety.sha256,
                                  replacement_identity=replacement_identity,
                                  transition=(required, target_version, preserved.name),
                                  restore_evidence=evidence)
            if evidence_version:
                _check_active_projection(database, expected, metadata, target_version)
            else:
                _check_active_v4(database, expected, metadata)
            pending_path(database).unlink()
    except BaseException as error:
        if preserved is not None:
            error.add_note(f"Verified maintenance artifacts retained at {preserved}. If pending, use check-active.")
        raise
    return MaintenanceResult(database, preserved, info.sha256, safety.sha256, expected)


def _replace_database(database: Path, bundle: Path | None, *, upgrade_to_v3: bool = False,
                      upgrade_to_v4: bool = False) -> MaintenanceResult:
    migrating = bundle is None

    def replace() -> MaintenanceResult:
        identity = ApplicationWrites._identity(database)
        version = _standalone(database)
        if bundle is not None and version == PRIVATE_EVIDENCE_SCHEMA_VERSION:
            if upgrade_to_v3 or upgrade_to_v4:
                raise MaintenanceError("V5 supports same-version restore only.")
            return _replace_projection_locked(database, bundle, target_version=version)
        if bundle is not None and version == PRIVATE_PROJECTION_SCHEMA_VERSION and not upgrade_to_v3:
            return _replace_projection_locked(database, bundle, target_version=version, upgrade=upgrade_to_v4)
        if upgrade_to_v4:
            raise MaintenanceError("Upgrade-and-restore to V4 requires an existing V4 target.")
        if migrating and version != SCHEMA_VERSION:
            raise MaintenanceError("Unqualified migration requires managed schema version 1. An upgraded schema is already active. Select --to-version 3 explicitly for V2.")
        if upgrade_to_v3 and version != CATALOG_SCHEMA_VERSION:
            raise MaintenanceError("Upgrade-and-restore requires an existing V3 target.")
        if version == CATALOG_SCHEMA_VERSION:
            _standalone(database, archived=True)
        previous = _digest(database)
        preserved = None
        verified = False
        try:
            with _workspace(database.parent, preserve_on_marker=pending_path(database)) as work:
                replacement = work / DATABASE_NAME
                source = work / "restore-source.db"
                source_info = None if migrating else _extract_backup(bundle, source)
                if source_info is not None:
                    if source_info.schema_version == PRIVATE_EVIDENCE_SCHEMA_VERSION:
                        raise MaintenanceError("A V5 backup requires an existing V5 target.")
                    if source_info.schema_version == PRIVATE_PROJECTION_SCHEMA_VERSION:
                        raise MaintenanceError("A V4 backup requires an existing V4 target.")
                    if source_info.schema_version == CATALOG_SCHEMA_VERSION and version != CATALOG_SCHEMA_VERSION:
                        raise MaintenanceError("A V3 backup requires an existing V3 target.")
                    if version == CATALOG_SCHEMA_VERSION and (source_info.schema_version != CATALOG_SCHEMA_VERSION) != upgrade_to_v3:
                        raise MaintenanceError("Use explicit upgrade-and-restore for an older backup into V3; use ordinary restore for V3 backups.")
                    with source.open("rb") as original, replacement.open("xb") as stage:
                        shutil.copyfileobj(original, stage)
                source_digest = previous if migrating else source_info.sha256
                preserved = _backup(database, "pre-migration" if migrating else "pre-restore", offline=True)
                safety = verify_backup(preserved)
                if safety.schema_version != version:
                    raise MaintenanceError("Safety backup schema version does not match the active database.")
                if version == CATALOG_SCHEMA_VERSION and safety.sha256 != previous:
                    raise MaintenanceError("Verified V3 safety backup does not match the accepted target image.")
                if ApplicationWrites._identity(database) != identity or sidecars(database) or _digest(database) != previous:
                    raise MaintenanceError("Managed database changed before replacement.")
                if migrating:
                    # Upgrade the verified snapshot, never the active file.
                    if _extract_backup(preserved, source) != safety:
                        raise MaintenanceError("Verified migration backup changed before staging.")
                    shutil.copyfile(source, replacement)
                replacement_version = _standalone(replacement, archived=True)
                if replacement_version == SCHEMA_VERSION and (migrating or version in (RECEIPT_SCHEMA_VERSION, CATALOG_SCHEMA_VERSION)):
                    with _closing(get_connection(replacement)) as connection:
                        _prepare_v2_staged_image(connection)
                    replacement_version = RECEIPT_SCHEMA_VERSION
                if version == CATALOG_SCHEMA_VERSION and replacement_version == RECEIPT_SCHEMA_VERSION:
                    v2_stage = work / "verified-v2.db"
                    shutil.copyfile(replacement, v2_stage)
                    with _closing(get_connection(replacement)) as connection:
                        _prepare_v3_staged_image(connection)
                        with _closing(get_connection(v2_stage, read_only=True)) as staged_v2:
                            _verify_v3_preservation(staged_v2, connection)
                    replacement_version = CATALOG_SCHEMA_VERSION
                restored = None
                if not migrating and replacement_version in (RECEIPT_SCHEMA_VERSION, CATALOG_SCHEMA_VERSION):
                    displaced = _offline_metadata(database) if version in (
                        RECEIPT_SCHEMA_VERSION, CATALOG_SCHEMA_VERSION) else None
                    restored = _rotate_staged_epoch(replacement, displaced, fresh_identity=source_info.schema_version == SCHEMA_VERSION)
                _verify_restored_rows(source, replacement, version if migrating else source_info.schema_version,
                                      replacement_version)
                replacement_identity = ApplicationWrites._identity(replacement)
                if _standalone(replacement, archived=True) != replacement_version:
                    raise MaintenanceError("Replacement database has an unexpected schema version.")
                expected = _digest(replacement)
                if ApplicationWrites._identity(database) != identity or sidecars(database) or _digest(database) != previous:
                    raise MaintenanceError("Managed database changed before replacement.")
                if version == CATALOG_SCHEMA_VERSION:
                    if verify_backup(preserved) != safety or _digest(source) != source_digest:
                        raise MaintenanceError("Verified restore evidence changed before activation.")
                    if ApplicationWrites._identity(database) != identity or sidecars(database) or _digest(database) != previous:
                        raise MaintenanceError("Managed database changed before replacement.")
                    _activate_replacement(database, replacement, previous, expected, source_digest, safety.sha256,
                                          replacement_identity=replacement_identity,
                                          transition=(CATALOG_SCHEMA_VERSION, CATALOG_SCHEMA_VERSION, preserved.name),
                                          restore_evidence={
                                              "workspace": work.name, "source_version": source_info.schema_version,
                                              "database_id": restored.database_id.hex(), "epoch": restored.active_write_epoch.hex(),
                                          })
                else:
                    _activate_replacement(database, replacement, previous, expected, source_digest, safety.sha256,
                                          replacement_identity=replacement_identity)
                _check_active(database, expected)
                verified = True
                if version == CATALOG_SCHEMA_VERSION:
                    if _offline_metadata(database) != restored:
                        raise MaintenanceError("Active V3 restore metadata differs from the verified replacement.")
                    pending_path(database).unlink()
            if version != CATALOG_SCHEMA_VERSION:
                pending_path(database).unlink()
        except BaseException as error:
            if preserved is not None:
                error.add_note(f"Verified pre-restore backup retained at {preserved}.")
                if verified:
                    error.add_note("The replacement database was verified. Cleanup or pending maintenance acknowledgement did not finish.")
                error.add_note("Check the active database and the retained safety backup. If maintenance is pending, use check-active before restarting.")
            raise
        return MaintenanceResult(database, preserved, source_digest, safety.sha256, expected)

    return _owned_operation(database, replace, exclusive=True)


def _verify_restored_rows(source: Path, replacement: Path, source_version: int, target_version: int, *,
                          metadata_changed: bool = True) -> None:
    with _closing(get_connection(source, read_only=True)) as original, \
         _closing(get_connection(replacement, read_only=True)) as restored:
        original.execute("BEGIN")
        restored.execute("BEGIN")
        _verify_offline_rows(original, restored, source_version, metadata_changed=metadata_changed)
        if target_version == PRIVATE_EVIDENCE_SCHEMA_VERSION:
            if original.execute("PRAGMA encoding").fetchone() != restored.execute("PRAGMA encoding").fetchone():
                raise MaintenanceError("V5 replacement did not preserve the source encoding.")
            if (source_version == PRIVATE_PROJECTION_SCHEMA_VERSION
                    and restored.execute("SELECT 1 FROM evidence_intake_receipts LIMIT 1").fetchone()):
                raise MaintenanceError("A newly migrated V5 database must have empty evidence history.")
        if source_version == SCHEMA_VERSION and target_version in RECEIPT_READ_VERSIONS:
            if restored.execute("SELECT 1 FROM operation_receipts LIMIT 1").fetchone():
                raise MaintenanceError("An upgraded V1 restore must have an empty financial receipt table.")
        if source_version not in CATALOG_READ_VERSIONS and target_version in CATALOG_READ_VERSIONS:
            _verify_new_catalog(restored)


def restore_backup(bundle: Path, data_root: Path | None = None, *, upgrade_to_v3: bool = False,
                   upgrade_to_v4: bool = False) -> MaintenanceResult:
    """Restore a verified bundle while retaining a mandatory safety backup."""
    if upgrade_to_v3 and upgrade_to_v4:
        raise MaintenanceError("Select only one restore target schema.")
    return _replace_database(_managed_target(data_root), Path(bundle), upgrade_to_v3=upgrade_to_v3,
                             upgrade_to_v4=upgrade_to_v4)


def migrate_database(data_root: Path | None = None, *, to_version: int = RECEIPT_SCHEMA_VERSION) -> MaintenanceResult:
    """Upgrade a managed v1 database offline, preserving a verified v1 backup."""
    if type(to_version) is not int or to_version not in MANAGED_TARGET_VERSIONS:
        raise MaintenanceError("Choose migration target version 2, 3, 4 or 5.")
    if to_version in (PRIVATE_PROJECTION_SCHEMA_VERSION, PRIVATE_EVIDENCE_SCHEMA_VERSION):
        database = _managed_target(data_root)
        return _owned_operation(database, lambda: _replace_projection_locked(database, None, target_version=to_version),
                                exclusive=True)
    if to_version == CATALOG_SCHEMA_VERSION:
        return _migrate_v2_to_v3(data_root)
    return _replace_database(_managed_target(data_root), None)


def _require_hot_journal(database: Path) -> Path:
    ApplicationWrites._identity(database)
    journal = database.with_name(database.name + "-journal")
    if sidecars(database) != (journal,):
        raise MaintenanceError("Controlled recovery requires a single rollback journal. Keep any WAL/SHM or other files together for offline investigation.")
    try:
        with _read_snapshot(database) as source:
            source.execute("PRAGMA user_version").fetchone()
    except sqlite3.Error as error:
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_READONLY_ROLLBACK:
            return journal
        raise
    raise MaintenanceError("SQLite did not report a hot rollback journal. Keep the existing files intact.")


def _recover_with_sqlite(database: Path) -> None:
    with _closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=2)) as connection:
        _validate_managed(connection)


def recover_database(data_root: Path | None = None) -> MaintenanceResult:
    """Explicitly recover a single-database hot rollback journal through SQLite."""
    database = _managed_target(data_root)

    def recover() -> MaintenanceResult:
        journal = _require_hot_journal(database)
        originals = (database, journal)
        identities = tuple(ApplicationWrites._identity(path) for path in originals)
        hashes = tuple(_digest(path) for path in originals)
        directory = _artifact_directory(database, "recovery")
        preserved = Path(tempfile.mkdtemp(prefix="original-", dir=directory))
        try:
            for source, digest in zip(originals, hashes):
                saved = preserved / source.name
                shutil.copyfile(source, saved)
                if _digest(saved) != digest:
                    raise MaintenanceError("Original recovery files could not be preserved intact.")
            # Rehearse with the original basenames. The supported application
            # writes one database per transaction and denies ATTACH.
            with _workspace(database.parent) as work:
                for source in originals:
                    shutil.copyfile(preserved / source.name, work / source.name)
                rehearsal = work / database.name
                _require_hot_journal(rehearsal)
                _recover_with_sqlite(rehearsal)
                recovered_version = _standalone(rehearsal)
                expected = _digest(rehearsal)
            if (
                tuple(ApplicationWrites._identity(path) for path in originals) != identities
                or tuple(_digest(path) for path in originals) != hashes
                or sidecars(database) != (journal,)
            ):
                raise MaintenanceError("Original recovery files changed during preservation.")
            # The unrecovered main file is not a valid state to acknowledge, even
            # if someone later separates it from the hot journal.
            if recovered_version in CATALOG_READ_VERSIONS:
                evidence = {
                    "directory": preserved.name, "database": hashes[0], "journal": hashes[1],
                }
                if recovered_version == PRIVATE_PROJECTION_SCHEMA_VERSION:
                    evidence["schema_version"] = recovered_version
                _write_marker(database, None, expected, recovery_evidence=evidence)
            else:
                _write_marker(database, None, expected)
            _recover_with_sqlite(database)
            _check_active(database, expected)
            pending_path(database).unlink()
        except BaseException as error:
            error.add_note(f"Recovery artifacts retained at {preserved}. Keep original files together.")
            error.add_note("If maintenance is pending, verify the active database before restarting. Do not delete or edit journals.")
            raise
        return MaintenanceResult(database, preserved)

    return _owned_operation(database, recover, exclusive=True)


def _unique_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate marker field")
    return result


def _read_pending_marker(marker: Path) -> dict:
    ApplicationWrites._identity(marker)
    try:
        with marker.open("rb") as stream:
            payload = stream.read(4097)
        if len(payload) > 4096:
            raise ValueError("Marker too large")
        expected = json.loads(payload, object_pairs_hook=_unique_json_object)
        keys = {"previous", "expected"}
        provenance = {"source_digest", "safety_backup_digest"}
        transition = keys | provenance | {"schema_transition", "safety_backup"}
        allowed = (keys, keys | provenance, transition, transition | {"restore_evidence"},
                   keys | {"recovery_evidence"})
        if (
            not isinstance(expected, dict) or set(expected) not in allowed
            or not _valid_digest(expected["expected"])
            or (expected["previous"] is not None and not _valid_digest(expected["previous"]))
            or (provenance <= expected.keys() and (
                expected["previous"] is None or not all(_valid_digest(expected[key]) for key in provenance)
            ))
        ):
            raise ValueError("Invalid marker")
        if "schema_transition" in expected:
            restore = "restore_evidence" in expected
            if (
                expected["schema_transition"] not in (([3, 3], [4, 4], [5, 5]) if restore else ([2, 3], [3, 4], [4, 5]))
                or any(type(version) is not int for version in expected["schema_transition"])
                or expected["previous"] == expected["expected"]
                or expected["previous"] != expected["safety_backup_digest"]
                or not re.fullmatch(r"pre-(?:restore|migration)-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}\.riskbackup", expected["safety_backup"])
                or not expected["safety_backup"].startswith("pre-restore-" if restore else "pre-migration-")
                or (not restore and expected["source_digest"] != expected["previous"])
            ):
                raise ValueError("Invalid V3 transition evidence")
            if restore:
                evidence = expected["restore_evidence"]
                if (not isinstance(evidence, dict) or set(evidence) != {"workspace", "source_version", "database_id", "epoch"}
                        or type(evidence["source_version"]) is not int
                        or evidence["source_version"] not in MANAGED_VERSIONS
                        or evidence["source_version"] > expected["schema_transition"][1]
                        or (expected["schema_transition"][1] == PRIVATE_EVIDENCE_SCHEMA_VERSION
                            and evidence["source_version"] != PRIVATE_EVIDENCE_SCHEMA_VERSION)
                        or not re.fullmatch(r"\.portfolio-maintenance-[a-z0-9_]{8}", evidence["workspace"])
                        or any(not re.fullmatch(r"[0-9a-f]{32}", evidence[key]) for key in ("database_id", "epoch"))):
                    raise ValueError("Invalid V3 restore evidence")
                DatabaseMetadata(bytes.fromhex(evidence["database_id"]), bytes.fromhex(evidence["epoch"]))
        if "recovery_evidence" in expected:
            evidence = expected["recovery_evidence"]
            if (expected["previous"] is not None or not isinstance(evidence, dict)
                    or set(evidence) not in ({"directory", "database", "journal"},
                                             {"directory", "database", "journal", "schema_version"})
                    or ("schema_version" in evidence and evidence["schema_version"] != PRIVATE_PROJECTION_SCHEMA_VERSION)
                    or not re.fullmatch(r"original-[a-z0-9_]{8}", evidence["directory"])
                    or not all(_valid_digest(evidence[key]) for key in ("database", "journal"))):
                raise ValueError("Invalid recovery evidence")
    except (ValueError, TypeError, AttributeError, RecursionError) as error:
        raise MaintenanceError("Pending marker is invalid. Keep the database and all maintenance artifacts for offline inspection.") from error
    return expected


def _acknowledge_transition(database: Path, expected: dict, digest: str) -> None:
    try:
        directory = _artifact_directory(database, "backups", create=False)
    except FileNotFoundError as error:
        raise MaintenanceError("The retained safety backup directory is missing.") from error
    with _workspace() as work:
        safety_image = work / DATABASE_NAME
        safety = _extract_backup(directory / expected["safety_backup"], safety_image)
        original_version, target_version = expected["schema_transition"]
        def check_active_image(image: Path, digest: str, metadata: DatabaseMetadata):
            if target_version == PRIVATE_EVIDENCE_SCHEMA_VERSION:
                _check_active_projection(image, digest, metadata, target_version)
            elif target_version == PRIVATE_PROJECTION_SCHEMA_VERSION:
                _check_active_v4(image, digest, metadata)
            else:
                _check_active_v3(image, digest, metadata)
        if safety.schema_version != original_version or safety.sha256 != expected["safety_backup_digest"]:
            raise MaintenanceError("The retained safety backup does not match the maintenance marker.")
        restore = expected.get("restore_evidence")
        if restore is not None:
            workspace = _artifact_directory(database, restore["workspace"], create=False)
            source = workspace / "restore-source.db"
            if (_standalone(source, archived=True) != restore["source_version"]
                    or _digest(source) != expected["source_digest"]):
                raise MaintenanceError("The retained restore source does not match the maintenance marker.")
            metadata = DatabaseMetadata(bytes.fromhex(restore["database_id"]), bytes.fromhex(restore["epoch"]))
            displaced = _offline_metadata(safety_image)
            prior = _offline_metadata(source) if restore["source_version"] in MANAGED_TARGET_VERSIONS else None
            with _read_snapshot(source) as original, _read_snapshot(safety_image) as displaced_image:
                if (metadata.active_write_epoch == displaced.active_write_epoch
                        or (prior is None and metadata.database_id == displaced.database_id)
                        or (prior is not None and (metadata.database_id != prior.database_id
                                                   or metadata.active_write_epoch == prior.active_write_epoch
                                                   or _epoch_in_receipts(original, restore["source_version"], metadata.active_write_epoch)))
                        or (target_version == PRIVATE_EVIDENCE_SCHEMA_VERSION
                            and _epoch_in_receipts(displaced_image, target_version, metadata.active_write_epoch))):
                    raise MaintenanceError("The recorded restore does not satisfy identity and epoch fencing.")
        if digest == expected["previous"]:
            if _standalone(database, archived=True) != original_version:
                raise MaintenanceError("The original accepted image could not be verified.")
        elif restore is None:
            check_active_image(database, digest, _offline_metadata(safety_image))
            if target_version in (PRIVATE_PROJECTION_SCHEMA_VERSION, PRIVATE_EVIDENCE_SCHEMA_VERSION):
                _verify_restored_rows(safety_image, database, original_version, target_version, metadata_changed=False)
            else:
                with _closing(get_connection(safety_image, read_only=True)) as original, \
                     _closing(get_connection(database, read_only=True)) as active:
                    _verify_v3_preservation(original, active)
        else:
            check_active_image(database, digest, metadata)
            _verify_restored_rows(source, database, restore["source_version"], target_version)


def _acknowledge_v3_recovery(database: Path, evidence: dict) -> None:
    root = _artifact_directory(database, "recovery", create=False)
    preserved = root / evidence["directory"]
    if preserved.resolve() != preserved:
        raise MaintenanceError("Recovery storage is a filesystem alias.")
    for name, digest in ((DATABASE_NAME, evidence["database"]), (DATABASE_NAME + "-journal", evidence["journal"])):
        path = preserved / name
        ApplicationWrites._identity(path)
        if _digest(path) != digest:
            raise MaintenanceError("The retained recovery files do not match the maintenance marker.")
    if _standalone(database, archived=True) != evidence.get("schema_version", CATALOG_SCHEMA_VERSION):
        raise MaintenanceError("Recovered image schema differs from the maintenance marker.")


def check_active(data_root: Path | None = None) -> Path:
    """Validate and acknowledge a pending outcome if its expected active bytes are known."""
    database = _managed_target(data_root)

    def acknowledge() -> Path:
        marker = pending_path(database)
        expected = _read_pending_marker(marker)
        if sidecars(database):
            raise MaintenanceError("SQLite sidecars are present. Keep all maintenance artifacts.")
        digest = _digest(database)
        if digest not in (expected["previous"], expected["expected"]):
            raise MaintenanceError("Active database differs from the recorded valid states. Keep it offline and preserve all copies.")
        if "schema_transition" in expected:
            _acknowledge_transition(database, expected, digest)
        elif "recovery_evidence" in expected:
            _acknowledge_v3_recovery(database, expected["recovery_evidence"])
        elif _standalone(database) in _VERSIONED_MAINTENANCE:
            raise MaintenanceError("A V3, V4 or V5 image requires version-aware maintenance evidence.")
        if sidecars(database) or _digest(database) != digest:
            raise MaintenanceError("Active database changed during acknowledgement. Keep it offline.")
        marker.unlink()
        return database

    return _owned_operation(database, acknowledge, exclusive=True, allow_pending=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("backup", "verify", "restore", "upgrade-and-restore", "migrate", "recover", "check-active"):
        command = commands.add_parser(name)
        if name in ("verify", "restore", "upgrade-and-restore"):
            command.add_argument("bundle", type=Path)
        if name != "verify":
            command.add_argument("--data-root", type=Path)
        if name in ("restore", "migrate", "recover", "check-active"):
            command.add_argument("--confirm", required=True, action="store_true", help="Acknowledge offline maintenance.")
        if name == "migrate":
            command.add_argument("--to-version", choices=MANAGED_TARGET_VERSIONS, type=int, default=2)
        if name == "upgrade-and-restore":
            command.add_argument("--to-version", type=int, choices=(3, 4), default=3)
            command.add_argument("--confirm-replace-history", required=True, action="store_true",
                                 help="Replace V3 history with the older image, including catalog records and receipts absent from the source.")
    args = parser.parse_args()
    try:
        if args.command == "verify":
            verified = verify_backup(args.bundle)
            message = f"Verified backup (schema {verified.schema_version}, SHA-256 {verified.sha256})."
        elif args.command == "backup":
            message = f"Verified backup published at {create_backup(args.data_root)}"
        elif args.command == "check-active":
            message = f"Verified active database and cleared pending maintenance at {check_active(args.data_root)}"
        else:
            if args.command == "restore":
                result = restore_backup(args.bundle, args.data_root)
            elif args.command == "upgrade-and-restore":
                result = restore_backup(args.bundle, args.data_root,
                                        upgrade_to_v3=args.to_version == 3, upgrade_to_v4=args.to_version == 4)
            elif args.command == "migrate":
                result = migrate_database(args.data_root, to_version=args.to_version)
            else:
                result = recover_database(args.data_root)
            message = f"Verified active database at {result.database}. Preserved files at {result.preserved}"
            if result.activated_digest is not None:
                message += (
                    f"\nSource image SHA-256: {result.source_digest}"
                    f"\nSafety backup image SHA-256: {result.safety_backup_digest}"
                    f"\nActivated image SHA-256: {result.activated_digest}"
                )
        _print_cli(message, sys.stdout)
    except (DatabaseLifecycleError, RuntimeError, sqlite3.Error, OSError) as error:
        _print_cli(f"Maintenance did not complete: {error}", sys.stderr)
        for note in getattr(error, "__notes__", ()):
            _print_cli(note, sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
