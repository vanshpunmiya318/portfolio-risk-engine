"""Explicit provisioning tools for the local user's portfolio database."""

import argparse
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from itertools import zip_longest
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
from struct import pack
import sys
import tempfile
from time import monotonic
from typing import TextIO
import unicodedata
from uuid import uuid4

from riskengine.db.connection import get_connection
from riskengine.db.schema.loader import (
    CATALOG_SCHEMA_VERSION, PRIVATE_EVIDENCE_SCHEMA_VERSION, PRIVATE_PROJECTION_SCHEMA_VERSION, create_schema,
    schema_sql, v2_schema_statements, v3_catalog_statements,
)


SCHEMA_VERSION = 1
RECEIPT_SCHEMA_VERSION = 2
DEFAULT_CREATE_SCHEMA_VERSION = CATALOG_SCHEMA_VERSION
DEFAULT_ADOPT_SCHEMA_VERSION = RECEIPT_SCHEMA_VERSION
SUPPORTED_SCHEMA_VERSIONS = (0, SCHEMA_VERSION, RECEIPT_SCHEMA_VERSION)
FINANCIAL_RECEIPT_VERSIONS = (RECEIPT_SCHEMA_VERSION, CATALOG_SCHEMA_VERSION)
RECEIPT_READ_VERSIONS = (*FINANCIAL_RECEIPT_VERSIONS, PRIVATE_PROJECTION_SCHEMA_VERSION)
CATALOG_READ_VERSIONS = (CATALOG_SCHEMA_VERSION, PRIVATE_PROJECTION_SCHEMA_VERSION)
APPLICATION_SCHEMA_VERSIONS = (0, SCHEMA_VERSION, *RECEIPT_READ_VERSIONS)
MANAGED_TARGET_VERSIONS = (*RECEIPT_READ_VERSIONS, PRIVATE_EVIDENCE_SCHEMA_VERSION)
DATABASE_NAME = "portfolio.db"
REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
SIDECARS = ("-journal", "-wal", "-shm")
BACKUP_CONTENTION_SECONDS = 30


class DatabaseLifecycleError(ValueError):
    """A setup operation could not safely complete."""


def _database_files(path: Path) -> Iterator[Path]:
    yield path
    for suffix in SIDECARS:
        yield path.with_name(path.name + suffix)


def _invalid_windows_component(part: str) -> bool:
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(part)
    return Path(part).is_reserved() or ":" in part or part.endswith((" ", "."))


def managed_database_path(data_root: Path | None = None) -> Path:
    """Resolve the managed path without creating any directories."""
    if data_root is None:
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data or not Path(local_app_data).is_absolute():
            raise DatabaseLifecycleError("Set LOCALAPPDATA or supply an absolute --data-root.")
        data_root = Path(local_app_data) / "Portfolio Risk Engine"
    root = Path(data_root)
    if not root.is_absolute() or root.drive.startswith("\\\\"):
        raise DatabaseLifecycleError("Choose an absolute local directory for --data-root.")
    if os.name == "nt" and any(_invalid_windows_component(part) for part in root.parts[1:]):
        raise DatabaseLifecycleError("Choose a valid Windows directory for --data-root.")
    root = root.resolve()
    if root == Path(root.anchor) or root.drive.startswith("\\\\"):
        raise DatabaseLifecycleError("Choose a dedicated local directory for --data-root.")
    if root.is_relative_to(REPOSITORY_ROOT) or REPOSITORY_ROOT.is_relative_to(root):
        raise DatabaseLifecycleError("Choose a data directory outside the application repository.")
    return root / DATABASE_NAME


def _schema_objects(connection: sqlite3.Connection) -> list[tuple]:
    # Table DDL includes column definitions, CHECKs, UNIQUEs and foreign keys.
    # Include explicit and automatically generated indexes and reject unknown objects.
    return connection.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema "
        "WHERE name NOT IN ('sqlite_stat1', 'sqlite_stat4') "
        "ORDER BY type, name"
    ).fetchall()


def schema_version(connection: sqlite3.Connection, *, application: bool = False) -> int:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version not in (APPLICATION_SCHEMA_VERSIONS if application else SUPPORTED_SCHEMA_VERSIONS):
        raise DatabaseLifecycleError(f"Unsupported schema version {version}.")
    return version


def validate_structure(connection: sqlite3.Connection) -> None:
    _validate_schema_objects(connection, schema_version(connection))


def validate_v3_application_structure(connection: sqlite3.Connection) -> None:
    if schema_version(connection, application=True) != CATALOG_SCHEMA_VERSION:
        raise DatabaseLifecycleError("Expected a V3 application image.")
    if connection.execute("PRAGMA journal_mode").fetchone() != ("delete",):
        raise DatabaseLifecycleError("V3 application access requires a standalone rollback-journal database.")
    _validate_schema_objects(connection, CATALOG_SCHEMA_VERSION)
    read_database_metadata(connection)


def _validate_schema_objects(connection: sqlite3.Connection, version: int) -> None:
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(schema_sql(version))
        expected = _schema_objects(reference)
    actual = _schema_objects(connection)
    if actual != expected:
        expected_objects = {(kind, name): definition for kind, name, *definition in expected}
        actual_objects = {(kind, name): definition for kind, name, *definition in actual}
        differences = sorted(
            f"{kind} {name}" for kind, name in expected_objects.keys() | actual_objects.keys()
            if expected_objects.get((kind, name)) != actual_objects.get((kind, name))
        )
        raise DatabaseLifecycleError("Incompatible database schema: " + ", ".join(differences))


@dataclass(frozen=True)
class DatabaseMetadata:
    database_id: bytes
    active_write_epoch: bytes

    def __post_init__(self) -> None:
        tokens = (self.database_id, self.active_write_epoch)
        if not all(type(token) is bytes and len(token) == 16 and any(token) for token in tokens):
            raise DatabaseLifecycleError("Invalid database identity or write epoch.")
        if self.database_id == self.active_write_epoch:
            raise DatabaseLifecycleError("Database identity and write epoch must be distinct.")

    @classmethod
    def generate(cls) -> "DatabaseMetadata":
        return cls(uuid4().bytes, uuid4().bytes)

    def next_epoch(self) -> "DatabaseMetadata":
        """Generate metadata for a replacement history without changing its identity."""
        epoch = uuid4().bytes
        while epoch in (self.database_id, self.active_write_epoch):
            epoch = uuid4().bytes
        return DatabaseMetadata(self.database_id, epoch)


def read_database_metadata(connection: sqlite3.Connection) -> DatabaseMetadata:
    rows = connection.execute(
        "SELECT singleton, database_id, active_write_epoch FROM database_metadata"
    ).fetchall()
    if len(rows) != 1 or rows[0][0] != 1:
        raise DatabaseLifecycleError("Expected exactly one database metadata row.")
    return DatabaseMetadata(*rows[0][1:])


def _validate(connection: sqlite3.Connection) -> int:
    version = schema_version(connection)
    validate_structure(connection)
    if version == RECEIPT_SCHEMA_VERSION:
        read_database_metadata(connection)
    _validate_integrity(connection)
    return version


def _validate_integrity(connection: sqlite3.Connection) -> None:
    if connection.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",):
        raise DatabaseLifecycleError("SQLite integrity check failed. Use a verified backup.")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise DatabaseLifecycleError("Database has foreign-key violations. Use a verified backup.")


def _catalog_text(value: object, maximum: int | None = None) -> bool:
    return (type(value) is str and bool(value.strip()) and (maximum is None or len(value) <= maximum)
            and not any(unicodedata.category(char) in {"Cc", "Cs"} for char in value))


def _validate_v3_catalog(connection: sqlite3.Connection) -> None:
    for identity, ticker, name, asset_type, currency, sector, provider, listing, mapped in connection.execute("""
        SELECT i.id, i.ticker, i.name, i.asset_type, i.currency, i.sector, i.primary_source,
               l.instrument_id, m.instrument_id
        FROM instruments AS i
        LEFT JOIN instrument_listings AS l ON l.instrument_id = i.id
        LEFT JOIN instrument_provider_mappings AS m ON m.instrument_id = i.id AND m.provider = i.primary_source
        WHERE i.catalog_origin = 'manual'
    """):
        if (identity <= 0 or listing is None or asset_type not in ("common_stock", "etf") or currency != "USD"
                or not _catalog_text(ticker) or not _catalog_text(name)
                or (sector is not None and not _catalog_text(sector))):
            raise DatabaseLifecycleError("Invalid V3 manual instrument.")
        if provider is not None and (provider not in ("tiingo", "yahoo_finance") or mapped is None):
            raise DatabaseLifecycleError("Invalid V3 manual provider assignment.")

    for venue, symbol, key, reference, status, verification in connection.execute("""
        SELECT venue_mic, display_symbol, listing_symbol_key, listing_reference, identity_status,
               verification_reference FROM instrument_listings
    """):
        if (venue not in ("XNAS", "XNYS", "ARCX") or type(symbol) is not str
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,31}", symbol) or key != symbol.upper()
                or not _catalog_text(reference, 2048) or status not in ("user_supplied", "verified")
                or (status == "verified" and not _catalog_text(verification, 2048))
                or (status == "user_supplied" and verification is not None)):
            raise DatabaseLifecycleError("Invalid V3 listing identity or evidence.")

    for provider, key, symbol, reference, status in connection.execute("""
        SELECT m.provider, m.provider_listing_key, m.provider_symbol, m.verification_reference, l.identity_status
        FROM instrument_provider_mappings AS m
        LEFT JOIN instrument_listings AS l ON l.instrument_id = m.instrument_id
    """):
        if (provider not in ("tiingo", "yahoo_finance") or status != "verified" or not _catalog_text(key, 128)
                or not _catalog_text(symbol, 128) or not _catalog_text(reference, 2048)):
            raise DatabaseLifecycleError("Invalid V3 provider mapping or evidence.")

    if connection.execute("""
        SELECT 1 FROM instrument_catalog_receipts AS r
        LEFT JOIN instruments AS i ON i.id = r.instrument_id
        LEFT JOIN instrument_listings AS l ON l.instrument_id = r.instrument_id
        WHERE i.catalog_origin IS NOT 'manual' OR l.instrument_id IS NULL
        LIMIT 1
    """).fetchone() is not None:
        raise DatabaseLifecycleError("Invalid V3 catalog receipt effect.")


def validate_v3_image(connection: sqlite3.Connection) -> None:
    """Validate a private V3 image or a caller-held snapshot, without activating it."""
    if connection.execute("PRAGMA user_version").fetchone() != (CATALOG_SCHEMA_VERSION,):
        raise DatabaseLifecycleError("Internal catalog validation requires schema version 3.")
    try:
        _validate_schema_objects(connection, CATALOG_SCHEMA_VERSION)
        read_database_metadata(connection)
        # integrity_check alone can honor a connection's ignore_check_constraints setting.
        if connection.execute("PRAGMA ignore_check_constraints").fetchone() != (0,):
            raise DatabaseLifecycleError("V3 validation requires SQLite CHECK constraints enabled.")
        _validate_integrity(connection)
        _validate_v3_catalog(connection)
    except (sqlite3.Error, UnicodeError):
        raise DatabaseLifecycleError("V3 image data could not be read or validated.") from None


def _prepare_v3_staged_image(connection: sqlite3.Connection) -> None:
    """Rebuild the instrument parent on an owned, unpublished V2 image."""
    if connection.in_transaction or _validate(connection) != RECEIPT_SCHEMA_VERSION:
        raise DatabaseLifecycleError("Staged upgrade requires an idle V2 database.")
    parent, *catalog = v3_catalog_statements()
    connection.execute("PRAGMA foreign_keys=OFF")
    try:
        if connection.execute("PRAGMA foreign_keys").fetchone() != (0,):
            raise DatabaseLifecycleError("Could not disable foreign keys on the staging connection.")
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(parent.replace('CREATE TABLE "instruments"', 'CREATE TABLE "instruments_v3"', 1))
            connection.execute("""
                INSERT INTO instruments_v3(id, ticker, name, asset_type, currency, sector, primary_source, catalog_origin)
                SELECT id, ticker, name, asset_type, currency, sector, primary_source, 'inherited_unknown' FROM instruments
            """)
            connection.execute("DROP TABLE instruments")
            connection.execute("ALTER TABLE instruments_v3 RENAME TO instruments")
            for statement in catalog:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version={CATALOG_SCHEMA_VERSION}")
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
    finally:
        connection.execute("PRAGMA foreign_keys=ON")
    if connection.execute("PRAGMA foreign_keys").fetchone() != (1,):
        raise DatabaseLifecycleError("Could not restore foreign-key enforcement on the staging connection.")
    validate_v3_image(connection)


_V2_TABLE_KEYS = {
    "instruments": "id", "portfolios": "id", "transactions": "id", "cash_flows": "id", "prices": "id",
    "corporate_actions": "id", "corporate_action_coverage": "id", "database_metadata": "singleton",
    "operation_receipts": "write_epoch, operation_id",
}
_V3_NEW_TABLES = {"instrument_listings", "instrument_provider_mappings", "instrument_catalog_receipts"}


def _preserved_values(connection: sqlite3.Connection, table: str, order: str, *, catalog_origin: bool = False):
    columns = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
    if table == "instruments" and columns[-1] == "catalog_origin" and not catalog_origin:
        columns.pop()
    # Compare storage classes and bytes separately so TEXT and BLOB cannot alias.
    fields = ", ".join(f"typeof({name}), CASE WHEN typeof({name})='text' THEN CAST({name} AS BLOB) ELSE {name} END"
                       for name in columns)
    for row in connection.execute(f"SELECT {fields} FROM {table} ORDER BY {order}"):
        yield tuple(pack(">d", value) if type(value) is float else value for value in row)


def _verify_v3_preservation(source: sqlite3.Connection, staged: sqlite3.Connection) -> None:
    if _validate(source) != RECEIPT_SCHEMA_VERSION:
        raise DatabaseLifecycleError("Preservation verification requires a V2 source.")
    validate_v3_image(staged)

    def unchanged_schema(connection):
        return [item for item in _schema_objects(connection)
                if item[:2] != ("table", "instruments") and item[2] not in _V3_NEW_TABLES]

    if unchanged_schema(source) != unchanged_schema(staged):
        raise DatabaseLifecycleError("Migration changed the dependent schema or indexes.")
    for table, order in _V2_TABLE_KEYS.items():
        pairs = zip_longest(_preserved_values(source, table, order), _preserved_values(staged, table, order))
        if any(before != after for before, after in pairs):
            raise DatabaseLifecycleError(f"Migration did not preserve rows in {table}.")
    _verify_new_catalog(staged)


def _verify_new_catalog(staged: sqlite3.Connection) -> None:
    if staged.execute("SELECT 1 FROM instruments WHERE catalog_origin <> 'inherited_unknown' LIMIT 1").fetchone():
        raise DatabaseLifecycleError("Migration altered inherited catalog origin.")
    for table in _V3_NEW_TABLES:
        if staged.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            raise DatabaseLifecycleError("New catalog tables must be empty after migration.")


def validate_offline_image(connection: sqlite3.Connection) -> int:
    """Lifecycle admission is separate from the application's supported versions."""
    version, = connection.execute("PRAGMA user_version").fetchone()
    if version == CATALOG_SCHEMA_VERSION:
        validate_v3_image(connection)
        return CATALOG_SCHEMA_VERSION
    if version == PRIVATE_PROJECTION_SCHEMA_VERSION:
        from riskengine.db.private_v4 import validate_private_v4_image

        validate_private_v4_image(connection)
        return PRIVATE_PROJECTION_SCHEMA_VERSION
    if version == PRIVATE_EVIDENCE_SCHEMA_VERSION:
        from riskengine.db.private_v5 import validate_private_v5_image

        validate_private_v5_image(connection)
        return PRIVATE_EVIDENCE_SCHEMA_VERSION
    return _validate(connection)


def _verify_offline_rows(source: sqlite3.Connection, target: sqlite3.Connection, version: int,
                         *, metadata_changed: bool = False) -> None:
    keys = _V2_TABLE_KEYS.copy()
    if version in (0, SCHEMA_VERSION):
        del keys["operation_receipts"]
        del keys["database_metadata"]
    elif metadata_changed:
        del keys["database_metadata"]
    include_origin = version in (*CATALOG_READ_VERSIONS, PRIVATE_EVIDENCE_SCHEMA_VERSION)
    if include_origin:
        keys.update(instrument_listings="instrument_id", instrument_provider_mappings="instrument_id, provider",
                    instrument_catalog_receipts="write_epoch, operation_id")
    if version in (PRIVATE_PROJECTION_SCHEMA_VERSION, PRIVATE_EVIDENCE_SCHEMA_VERSION):
        keys.update(corporate_action_projection_versions="projection_id",
                    corporate_action_legacy_members="projection_id, ex_date, action_type",
                    corporate_action_projection_heads="instrument_id",
                    corporate_action_active_bindings="action_id")
    if version == PRIVATE_EVIDENCE_SCHEMA_VERSION:
        keys.update(
            evidence_contract_versions="contract_id", evidence_listing_versions="listing_id",
            evidence_mapping_versions="mapping_id", evidence_event_versions="mapping_id, event_key, event_version",
            evidence_observations="observation_id",
            evidence_observation_events="observation_id, event_key, event_version",
            evidence_intake_receipts="revision",
        )
    for table, order in keys.items():
        if any(before != after for before, after in zip_longest(
                _preserved_values(source, table, order, catalog_origin=include_origin),
                _preserved_values(target, table, order, catalog_origin=include_origin))):
            raise DatabaseLifecycleError(f"Lifecycle operation did not preserve rows in {table}.")


def _epoch_in_receipts(connection: sqlite3.Connection, version: int, epoch: bytes) -> bool:
    tables = ("operation_receipts",)
    if version in (*CATALOG_READ_VERSIONS, PRIVATE_EVIDENCE_SCHEMA_VERSION):
        tables += ("instrument_catalog_receipts",)
    if version == PRIVATE_EVIDENCE_SCHEMA_VERSION:
        tables += ("evidence_intake_receipts",)
    return any(connection.execute(f"SELECT 1 FROM {table} WHERE write_epoch=? LIMIT 1", (epoch,)).fetchone()
               for table in tables)


def _fresh_epoch(connection: sqlite3.Connection, version: int, database_id: bytes, *excluded: bytes | None,
                 displaced: sqlite3.Connection | None = None) -> bytes:
    while True:
        epoch = uuid4().bytes
        if (any(epoch) and epoch != database_id and epoch not in excluded
                and not _epoch_in_receipts(connection, version, epoch)
                and (displaced is None or not _epoch_in_receipts(displaced, version, epoch))):
            return epoch


def _fresh_database_id(*excluded: bytes) -> bytes:
    while True:
        database_id = uuid4().bytes
        if any(database_id) and database_id not in excluded:
            return database_id


def _prepare_v2_staged_image(connection: sqlite3.Connection) -> DatabaseMetadata:
    """Install v2 metadata on a caller-owned, unpublished v0/v1 staging image."""
    if connection.in_transaction:
        raise DatabaseLifecycleError("Staged image preparation requires an idle connection.")
    connection.execute("BEGIN IMMEDIATE")
    try:
        if schema_version(connection) not in (0, SCHEMA_VERSION):
            raise DatabaseLifecycleError("Staged upgrade requires a schema version 0 or 1 database.")
        _validate(connection)
        for statement in v2_schema_statements():
            connection.execute(statement)
        metadata = DatabaseMetadata.generate()
        connection.execute(
            "INSERT INTO database_metadata VALUES (1, ?, ?)",
            (metadata.database_id, metadata.active_write_epoch),
        )
        connection.execute(f"PRAGMA user_version = {RECEIPT_SCHEMA_VERSION}")
        _validate(connection)
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    return metadata


def _source_identity(path: Path) -> tuple[int, int]:
    backup_help = "Use a standalone database produced by a supported SQLite backup or export."
    try:
        metadata = path.stat()
    except FileNotFoundError as error:
        raise DatabaseLifecycleError(f"Database file not found: {path}") from error
    except OSError as error:
        raise DatabaseLifecycleError(f"Could not verify source database identity: {path}. {backup_help}") from error
    if not stat.S_ISREG(metadata.st_mode):
        raise DatabaseLifecycleError(f"Source is not a regular database file: {path}. {backup_help}")
    if not metadata.st_dev or not metadata.st_ino or metadata.st_nlink < 1:
        raise DatabaseLifecycleError(f"Could not verify source identity or hard-link count: {path}. {backup_help}")
    if metadata.st_nlink != 1:
        raise DatabaseLifecycleError(
            f"Source database has multiple hard links: {path}. SQLite journal files depend on the filename. "
            + backup_help
        )
    return metadata.st_dev, metadata.st_ino


@contextmanager
def _read_snapshot(path: Path) -> Iterator[sqlite3.Connection]:
    path = path.resolve()
    identity = _source_identity(path)
    with path.open("rb") as image:
        header = image.read(64)
    version = int.from_bytes(header[60:64], "big")
    if version == PRIVATE_PROJECTION_SCHEMA_VERSION:
        from riskengine.db.private_v4 import _check_standalone_source

        _check_standalone_source(path)
    if version == PRIVATE_EVIDENCE_SCHEMA_VERSION and (
        header[18:20] != b"\x01\x01" or any(os.path.lexists(p) for p in tuple(_database_files(path))[1:])
    ):
        raise DatabaseLifecycleError("Expected a standalone V5 database without SQLite sidecars.")
    with closing(get_connection(path, read_only=True)) as connection:
        if _source_identity(path) != identity:
            raise DatabaseLifecycleError("Source database changed while opening. Retry with a stable SQLite backup or export.")
        connection.execute("BEGIN")
        yield connection


def inspect_database(path: Path) -> int:
    """Inspect a supported schema without enabling it for production writes."""
    with _read_snapshot(Path(path)) as connection:
        return validate_offline_image(connection)


class _DestinationExistsError(DatabaseLifecycleError):
    """The destination itself appeared before no-overwrite publication."""


def _check_destination(destination: Path) -> None:
    for path in _database_files(destination):
        # Includes dangling symlinks, reparse points and hard links.
        if os.path.lexists(path):
            error = _DestinationExistsError if path == destination else DatabaseLifecycleError
            raise error(f"Destination or SQLite sidecar already exists: {path}. Choose a new data root.")


def _publish(temporary: Path, destination: Path) -> None:
    # Windows rename fails if the target exists. On POSIX, linking provides
    # the equivalent atomic no-clobber operation on the same filesystem.
    if os.name == "nt":
        temporary.rename(destination)
    else:
        os.link(temporary, destination)


@contextmanager
def _provisioning_file(destination: Path) -> Iterator[Path]:
    _check_destination(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.parent.resolve() != destination.parent:
        raise DatabaseLifecycleError("Managed data directory changed during setup. Retry with a stable local path.")
    fd, name = tempfile.mkstemp(prefix=".portfolio-setup-", suffix=".db", dir=destination.parent)
    temporary = Path(name)
    primary_error = None
    try:
        os.close(fd)
        yield temporary
        _check_destination(destination)
        try:
            _publish(temporary, destination)
        except FileExistsError as error:
            raise _DestinationExistsError("Another operation created the destination. Choose a new data root.") from error
    except BaseException as error:
        primary_error = error
        raise
    finally:
        cleanup_errors = []
        for path in _database_files(temporary):
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                cleanup_errors.append((path, error))
        if cleanup_errors:
            failure = primary_error or DatabaseLifecycleError("Could not finish temporary database cleanup.")
            for path, error in cleanup_errors:
                failure.add_note(f"Could not remove temporary artifact {path}: {error}")
            if primary_error is None:
                raise failure from cleanup_errors[0][1]


def _finalize_database(path: Path, target_version: int, *, rotate_identity: bool = True) -> None:
    with closing(get_connection(path)) as connection:
        # A source in WAL mode can carry that setting into its backup. Publish
        # a standalone file with no dependency on temporary SQLite sidecars.
        if connection.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
            raise DatabaseLifecycleError("Could not finalize the database as a standalone file.")
        with connection:
            connection.execute("BEGIN")
            version = validate_offline_image(connection)
        if version in (0, SCHEMA_VERSION):
            _prepare_v2_staged_image(connection)
            if target_version == RECEIPT_SCHEMA_VERSION:
                return
            version = RECEIPT_SCHEMA_VERSION
        if version != target_version:
            if (version, target_version) != (RECEIPT_SCHEMA_VERSION, CATALOG_SCHEMA_VERSION):
                raise DatabaseLifecycleError("Unsupported adoption version transition. Select schema version 3 explicitly for a V3 source.")
            _prepare_v3_staged_image(connection)
            version = CATALOG_SCHEMA_VERSION
        if not rotate_identity:
            return
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            original = read_database_metadata(connection)
            database_id = _fresh_database_id(original.database_id)
            epoch = _fresh_epoch(connection, version, database_id, original.active_write_epoch)
            connection.execute("UPDATE database_metadata SET database_id = ?, active_write_epoch = ? WHERE singleton = 1",
                               (database_id, epoch))
            validate_offline_image(connection)


def _check_target_version(version: int) -> None:
    if type(version) is not int or version not in MANAGED_TARGET_VERSIONS:
        raise DatabaseLifecycleError("Choose managed schema version 2 or 3, or explicitly choose version 4 or 5.")


def _stage_v4_copy(source: Path | None, destination: Path) -> None:
    from riskengine.db.private_v4 import private_v4_image

    _copy_private_image(private_v4_image, source, destination)


def _stage_v5_copy(source: Path | None, destination: Path) -> None:
    from riskengine.db.private_v5 import private_v5_image

    _copy_private_image(private_v5_image, source, destination)


def _copy_private_image(build_image, source: Path | None, destination: Path) -> None:
    with build_image(source, scratch_root=destination.parent) as image:
        shutil.copyfile(image, destination)
    with closing(get_connection(destination, read_only=True)) as staged:
        staged.execute("BEGIN")
        validate_offline_image(staged)


def create_database(data_root: Path | None = None, *, schema: int = DEFAULT_CREATE_SCHEMA_VERSION) -> Path:
    _check_target_version(schema)
    destination = managed_database_path(data_root)
    with _provisioning_file(destination) as temporary:
        if schema == PRIVATE_EVIDENCE_SCHEMA_VERSION:
            _stage_v5_copy(None, temporary)
        elif schema == PRIVATE_PROJECTION_SCHEMA_VERSION:
            _stage_v4_copy(None, temporary)
        elif schema == RECEIPT_SCHEMA_VERSION:
            create_schema(temporary)
            _finalize_database(temporary, schema)
        else:
            with closing(get_connection(temporary)) as connection, connection:
                connection.executescript(schema_sql(schema))
                database_id = _fresh_database_id()
                metadata = DatabaseMetadata(database_id, _fresh_epoch(connection, schema, database_id))
                connection.execute("INSERT INTO database_metadata VALUES (1, ?, ?)",
                                   (metadata.database_id, metadata.active_write_epoch))
                validate_v3_image(connection)
    return destination


def _copy_snapshot(source: sqlite3.Connection, target: sqlite3.Connection) -> None:
    contention_started = None

    def progress(status: int, _remaining: int, _total: int) -> None:
        nonlocal contention_started
        if status not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            contention_started = None
            return
        now = monotonic()
        if contention_started is None:
            contention_started = now
        elif now - contention_started >= BACKUP_CONTENTION_SECONDS:
            raise DatabaseLifecycleError("SQLite backup is repeatedly locked. Close other database tools and retry.")

    source.backup(target, pages=128, progress=progress, sleep=0.1)


def adopt_database(source: Path, data_root: Path | None = None, *, schema: int = DEFAULT_ADOPT_SCHEMA_VERSION) -> Path:
    _check_target_version(schema)
    destination = managed_database_path(data_root)
    _check_destination(destination)
    with _read_snapshot(Path(source)) as source_connection:
        version = validate_offline_image(source_connection)
        if version == PRIVATE_EVIDENCE_SCHEMA_VERSION and schema != PRIVATE_EVIDENCE_SCHEMA_VERSION:
            raise DatabaseLifecycleError("Adopting a V5 source requires explicit schema version 5.")
        if schema == PRIVATE_EVIDENCE_SCHEMA_VERSION and version != PRIVATE_EVIDENCE_SCHEMA_VERSION:
            raise DatabaseLifecycleError("Adoption as V5 requires a V5 source. Use explicit managed migration for V4.")
        if version == PRIVATE_PROJECTION_SCHEMA_VERSION and schema != PRIVATE_PROJECTION_SCHEMA_VERSION:
            raise DatabaseLifecycleError("Adopting a V4 source requires explicit schema version 4.")
        if version == CATALOG_SCHEMA_VERSION and schema == RECEIPT_SCHEMA_VERSION:
            raise DatabaseLifecycleError("Adopting a V3 source requires explicit schema version 3.")
        with _provisioning_file(destination) as temporary:
            with closing(get_connection(temporary)) as target_connection:
                _copy_snapshot(source_connection, target_connection)
            if schema == PRIVATE_PROJECTION_SCHEMA_VERSION and version != PRIVATE_PROJECTION_SCHEMA_VERSION:
                _finalize_database(temporary, CATALOG_SCHEMA_VERSION, rotate_identity=False)
                _stage_v4_copy(temporary, temporary)
            _finalize_database(temporary, schema)
            with closing(get_connection(temporary, read_only=True)) as target:
                target.execute("BEGIN")
                _verify_offline_rows(source_connection, target, version, metadata_changed=True)
                if version == PRIVATE_EVIDENCE_SCHEMA_VERSION and (
                    source_connection.execute("PRAGMA encoding").fetchone() != target.execute("PRAGMA encoding").fetchone()
                ):
                    raise DatabaseLifecycleError("V5 adoption did not preserve the source encoding.")
                if version not in CATALOG_READ_VERSIONS and schema in CATALOG_READ_VERSIONS:
                    _verify_new_catalog(target)
    return destination


def _print_cli(message: str, stream: TextIO) -> None:
    if stream.encoding:
        message = message.encode(stream.encoding, errors="backslashreplace").decode(stream.encoding)
    print(message, file=stream)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="Create an empty managed database.")
    adopt = commands.add_parser("adopt", help="Copy a compatible database into managed storage.")
    inspect = commands.add_parser("inspect", help="Verify compatibility and show the schema version.")
    for command, default_version in ((create, DEFAULT_CREATE_SCHEMA_VERSION), (adopt, DEFAULT_ADOPT_SCHEMA_VERSION)):
        command.add_argument("--data-root", type=Path, help="Use an alternate absolute local data directory.")
        command.add_argument("--schema-version", type=int, choices=MANAGED_TARGET_VERSIONS, default=default_version)
    for command in (adopt, inspect):
        command.add_argument("database", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "inspect":
            version = inspect_database(args.database)
            _print_cli(f"Compatible database (schema version {version}).", sys.stdout)
        else:
            path = (
                create_database(args.data_root, schema=args.schema_version) if args.command == "create"
                else adopt_database(args.database, args.data_root, schema=args.schema_version)
            )
            _print_cli(f"Managed database (schema version {args.schema_version}): {path}", sys.stdout)
            if args.schema_version == PRIVATE_EVIDENCE_SCHEMA_VERSION:
                _print_cli("V5 is available for offline maintenance only.", sys.stdout)
            else:
                _print_cli("Set RISKENGINE_DB to this path and clear RISKENGINE_DEMO before starting the application.", sys.stdout)
    except (DatabaseLifecycleError, OSError, RuntimeError, sqlite3.Error) as error:
        _print_cli(f"Database setup failed: {error}", sys.stderr)
        for note in getattr(error, "__notes__", ()):
            _print_cli(note, sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
