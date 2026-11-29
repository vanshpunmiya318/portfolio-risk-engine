"""Back up, restore, migrate and explicitly recover managed portfolio databases."""

import argparse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import file_digest
import json
import os
from pathlib import Path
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
    DATABASE_NAME, RECEIPT_SCHEMA_VERSION, SCHEMA_VERSION, DatabaseLifecycleError, _copy_snapshot,
    _prepare_v2_staged_image, _print_cli, _provisioning_file, _read_snapshot, _validate,
    managed_database_path, read_database_metadata,
)
from riskengine.db.maintenance_lock import MaintenanceError, database_ownership, exists, pending_path, sidecars


FORMAT_VERSION = 1
MANIFEST = "manifest.json"
MANAGED_VERSIONS = (SCHEMA_VERSION, RECEIPT_SCHEMA_VERSION)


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
    version = _validate(connection)
    if version not in MANAGED_VERSIONS:
        raise MaintenanceError("Expected a managed schema version. Use lifecycle adoption for a legacy database.")
    return version


def _standalone(path: Path, *, archived: bool = False) -> int:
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


def _artifact_directory(database: Path, name: str) -> Path:
    directory = database.parent / name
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
) -> None:
    marker = {"previous": previous, "expected": expected}
    if source_digest is not None:
        marker.update(source_digest=source_digest, safety_backup_digest=safety_backup_digest)
    with pending_path(database).open("x", encoding="utf-8") as stream:
        json.dump(marker, stream)
        stream.flush()
        os.fsync(stream.fileno())


def _check_active(database: Path, expected: str) -> None:
    _standalone(database)
    if _digest(database) != expected:
        raise MaintenanceError("Active database differs from the expected database. Keep all preservation artifacts.")


def _rotate_staged_epoch(replacement: Path, discarded_epoch: bytes | None) -> None:
    with _closing(get_connection(replacement)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        metadata = read_database_metadata(connection)
        epoch = metadata.next_epoch().active_write_epoch
        while epoch == discarded_epoch or connection.execute(
            "SELECT 1 FROM operation_receipts WHERE write_epoch = ? LIMIT 1", (epoch,)
        ).fetchone():
            epoch = metadata.next_epoch().active_write_epoch
        connection.execute("UPDATE database_metadata SET active_write_epoch = ? WHERE singleton = 1", (epoch,))


def _replace_database(database: Path, bundle: Path | None) -> MaintenanceResult:
    migrating = bundle is None

    def replace() -> MaintenanceResult:
        identity = ApplicationWrites._identity(database)
        version = _standalone(database)
        if migrating and version != SCHEMA_VERSION:
            raise MaintenanceError("Offline migration requires managed schema version 1. Version 2 is already active.")
        previous = _digest(database)
        preserved = None
        verified = False
        try:
            with _workspace(database.parent, preserve_on_marker=pending_path(database)) as work:
                replacement = work / DATABASE_NAME
                source_digest = previous if migrating else _extract_backup(bundle, replacement).sha256
                preserved = _backup(database, "pre-migration" if migrating else "pre-restore", offline=True)
                safety = verify_backup(preserved)
                if safety.schema_version != version:
                    raise MaintenanceError("Safety backup schema version does not match the active database.")
                if ApplicationWrites._identity(database) != identity or sidecars(database) or _digest(database) != previous:
                    raise MaintenanceError("Managed database changed before replacement.")
                if migrating:
                    # Upgrade the verified snapshot, never the active file.
                    _extract_backup(preserved, replacement)
                replacement_version = _standalone(replacement, archived=True)
                if replacement_version == SCHEMA_VERSION and (migrating or version == RECEIPT_SCHEMA_VERSION):
                    with _closing(get_connection(replacement)) as connection:
                        _prepare_v2_staged_image(connection)
                    replacement_version = RECEIPT_SCHEMA_VERSION
                elif replacement_version == RECEIPT_SCHEMA_VERSION:
                    discarded_epoch = None
                    if version == RECEIPT_SCHEMA_VERSION:
                        with _closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
                            discarded_epoch = read_database_metadata(connection).active_write_epoch
                    _rotate_staged_epoch(replacement, discarded_epoch)
                if _standalone(replacement, archived=True) != replacement_version:
                    raise MaintenanceError("Replacement database has an unexpected schema version.")
                expected = _digest(replacement)
                if ApplicationWrites._identity(database) != identity or sidecars(database) or _digest(database) != previous:
                    raise MaintenanceError("Managed database changed before replacement.")
                _write_marker(database, previous, expected, source_digest=source_digest, safety_backup_digest=safety.sha256)
                # Same-volume replace. No SQLite handles are held on either file.
                os.replace(replacement, database)
                _check_active(database, expected)
                verified = True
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


def restore_backup(bundle: Path, data_root: Path | None = None) -> MaintenanceResult:
    """Restore a verified bundle while retaining a mandatory safety backup."""
    return _replace_database(_managed_target(data_root), Path(bundle))


def migrate_database(data_root: Path | None = None) -> MaintenanceResult:
    """Upgrade a managed v1 database offline, preserving a verified v1 backup."""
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
                _standalone(rehearsal)
                expected = _digest(rehearsal)
            if (
                tuple(ApplicationWrites._identity(path) for path in originals) != identities
                or tuple(_digest(path) for path in originals) != hashes
                or sidecars(database) != (journal,)
            ):
                raise MaintenanceError("Original recovery files changed during preservation.")
            # The unrecovered main file is not a valid state to acknowledge, even
            # if someone later separates it from the hot journal.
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


def check_active(data_root: Path | None = None) -> Path:
    """Validate and acknowledge a pending outcome if its expected active bytes are known."""
    database = _managed_target(data_root)

    def acknowledge() -> Path:
        marker = pending_path(database)
        ApplicationWrites._identity(marker)
        try:
            with marker.open("rb") as stream:
                payload = stream.read(4097)
                expected = json.loads(payload)
            keys = {"previous", "expected"}
            provenance = {"source_digest", "safety_backup_digest"}
            if (
                len(payload) > 4096 or not isinstance(expected, dict)
                or (set(expected) != keys and set(expected) != keys | provenance)
                or not _valid_digest(expected["expected"])
                or (expected["previous"] is not None and not _valid_digest(expected["previous"]))
                or (provenance <= expected.keys() and (
                    expected["previous"] is None or not all(_valid_digest(expected[key]) for key in provenance)
                ))
            ):
                raise ValueError("Invalid marker")
        except (ValueError, TypeError, AttributeError) as error:
            raise MaintenanceError("Pending marker is invalid. Keep the database and all maintenance artifacts for offline inspection.") from error
        _standalone(database)
        if _digest(database) not in (expected["previous"], expected["expected"]):
            raise MaintenanceError("Active database differs from the recorded valid states. Keep it offline and preserve all copies.")
        marker.unlink()
        return database

    return _owned_operation(database, acknowledge, exclusive=True, allow_pending=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("backup", "verify", "restore", "migrate", "recover", "check-active"):
        command = commands.add_parser(name)
        if name in ("verify", "restore"):
            command.add_argument("bundle", type=Path)
        if name != "verify":
            command.add_argument("--data-root", type=Path)
        if name in ("restore", "migrate", "recover", "check-active"):
            command.add_argument("--confirm", required=True, action="store_true", help="Acknowledge offline maintenance.")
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
            elif args.command == "migrate":
                result = migrate_database(args.data_root)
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
