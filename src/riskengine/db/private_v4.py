"""Unpublished projection images for offline development and validation."""

from contextlib import closing, contextmanager
from datetime import date
import math
import os
from pathlib import Path
import sqlite3
from struct import pack
from tempfile import TemporaryDirectory

from riskengine.db import lifecycle
from riskengine.db.connection import get_connection
from riskengine.db.schema.loader import (
    CATALOG_SCHEMA_VERSION,
    PRIVATE_PROJECTION_SCHEMA_VERSION,
    private_v4_projection_statements,
    private_v4_schema_sql,
    schema_sql,
)


def _ratio_bits(ratio: float) -> bytes:
    if type(ratio) is not float or not math.isfinite(ratio) or ratio <= 0:
        raise lifecycle.DatabaseLifecycleError("Legacy split ratio must be a finite positive binary64 value.")
    return pack(">d", ratio)


def _validate_slot(ex_date: str, action_type: str) -> None:
    if action_type != "SPLIT":
        raise lifecycle.DatabaseLifecycleError("Unsupported legacy corporate-action classification.")
    try:
        canonical = date.fromisoformat(ex_date).isoformat()
    except (TypeError, ValueError):
        canonical = None
    if canonical != ex_date or canonical is None:
        raise lifecycle.DatabaseLifecycleError("Legacy corporate-action date is not a canonical calendar date.")


def _validate_legacy_projections(connection: sqlite3.Connection) -> None:
    if connection.execute("""
        SELECT 1
        FROM corporate_action_projection_versions AS v
        LEFT JOIN corporate_action_projection_heads AS h
          ON h.instrument_id = v.instrument_id AND h.projection_id = v.projection_id
        WHERE h.projection_id IS NULL OR NOT EXISTS (
            SELECT 1 FROM corporate_action_legacy_members AS m WHERE m.projection_id = v.projection_id
        )
        LIMIT 1
    """).fetchone() is not None:
        raise lifecycle.DatabaseLifecycleError("Legacy projection needs an accepted head and at least one member.")

    for row in connection.execute("""
        SELECT a.id, a.instrument_id, a.ex_date, a.action_type, a.ratio,
               a.source, a.fetched_at,
               h.instrument_id, m.original_action_id, m.ratio_bits,
               m.source, m.fetched_at
        FROM corporate_actions AS a
        LEFT JOIN corporate_action_active_bindings AS b
          ON b.action_id = a.id AND b.ex_date = a.ex_date AND b.action_type = a.action_type
        LEFT JOIN corporate_action_projection_heads AS h ON h.projection_id = b.projection_id
        LEFT JOIN corporate_action_legacy_members AS m
          ON m.projection_id = b.projection_id AND m.ex_date = b.ex_date AND m.action_type = b.action_type
    """):
        (action_id, instrument_id, ex_date, action_type, ratio, source, fetched_at,
         owner, original_id, bits, original_source, original_fetched_at) = row
        _validate_slot(ex_date, action_type)
        if type(source) is not str or type(fetched_at) is not str or (
            instrument_id, action_id, _ratio_bits(ratio), source, fetched_at
        ) != (
            owner, original_id, bits, original_source, original_fetched_at
        ):
            raise lifecycle.DatabaseLifecycleError("Active corporate action does not match its accepted legacy member.")

    if connection.execute("""
        SELECT 1 FROM corporate_action_legacy_members AS m
        LEFT JOIN corporate_action_active_bindings AS b
          ON b.projection_id = m.projection_id AND b.ex_date = m.ex_date AND b.action_type = m.action_type
        WHERE b.action_id IS NULL LIMIT 1
    """).fetchone() is not None:
        raise lifecycle.DatabaseLifecycleError("Legacy projection member has no active binding.")


def validate_private_v4_image(connection: sqlite3.Connection) -> None:
    """Validate a private image or a caller-held snapshot without granting access."""
    try:
        if connection.execute("PRAGMA user_version").fetchone() != (PRIVATE_PROJECTION_SCHEMA_VERSION,):
            raise lifecycle.DatabaseLifecycleError("Private projection validation requires schema version 4.")
        if connection.execute("PRAGMA ignore_check_constraints").fetchone() != (0,):
            raise lifecycle.DatabaseLifecycleError("Private V4 validation requires SQLite CHECK constraints enabled.")
        if connection.execute("PRAGMA journal_mode").fetchone() != ("delete",):
            raise lifecycle.DatabaseLifecycleError("Private V4 requires a standalone rollback-journal image.")
        with closing(sqlite3.connect(":memory:")) as reference:
            reference.executescript(private_v4_schema_sql())
            if lifecycle._schema_objects(connection) != lifecycle._schema_objects(reference):
                raise lifecycle.DatabaseLifecycleError("Incompatible private V4 schema.")
        lifecycle.read_database_metadata(connection)
        lifecycle._validate_integrity(connection)
        lifecycle._validate_v3_catalog(connection)
        _validate_legacy_projections(connection)
    except (sqlite3.Error, UnicodeError):
        raise lifecycle.DatabaseLifecycleError("Private V4 image could not be read or validated.") from None


def _legacy_members(connection: sqlite3.Connection):
    for action_id, instrument, ex_date, kind, ratio, source, fetched_at in connection.execute("""
        SELECT id, instrument_id, ex_date, action_type, ratio, source, fetched_at FROM corporate_actions
    """):
        _validate_slot(ex_date, kind)
        if type(source) is not str or type(fetched_at) is not str:
            raise lifecycle.DatabaseLifecycleError("Legacy corporate-action source and retrieval metadata must be text.")
        # The initial version uses the instrument ID as its projection ID.
        yield instrument, ex_date, kind, action_id, _ratio_bits(ratio), source, fetched_at


def _initialize_projection(connection: sqlite3.Connection) -> None:
    for statement in private_v4_projection_statements():
        connection.execute(statement)
    connection.execute("""
        INSERT INTO corporate_action_projection_versions
        SELECT DISTINCT instrument_id, instrument_id, 'legacy_baseline' FROM corporate_actions
    """)
    connection.executemany(
        "INSERT INTO corporate_action_legacy_members VALUES (?, ?, ?, ?, ?, ?, ?)",
        _legacy_members(connection),
    )
    connection.execute("""
        INSERT INTO corporate_action_projection_heads
        SELECT instrument_id, projection_id FROM corporate_action_projection_versions
    """)
    connection.execute("""
        INSERT INTO corporate_action_active_bindings
        SELECT id, instrument_id, ex_date, action_type FROM corporate_actions
    """)
    connection.execute(f"PRAGMA user_version={PRIVATE_PROJECTION_SCHEMA_VERSION}")
    validate_private_v4_image(connection)


def _check_standalone_source(source: Path) -> None:
    # Check before SQLite opens the source, so even a read-only WAL open cannot create sidecars.
    lifecycle._source_identity(source)
    with source.open("rb") as stream:
        header = stream.read(20)
    if not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01" or any(
        os.path.lexists(sidecar) for sidecar in list(lifecycle._database_files(source))[1:]
    ):
        raise lifecycle.DatabaseLifecycleError("Private staging requires a standalone V3 source without sidecars.")


@contextmanager
def private_v4_image(source: Path | None = None, *, scratch_root: Path | None = None):
    """Yield a validated disposable image in an owned workspace. A supplied V3 source is read only."""
    with TemporaryDirectory(prefix="riskengine-private-v4-", dir=scratch_root) as workspace:
        target = Path(workspace) / "projection.db"
        with closing(get_connection(target)) as connection:
            if source is None:
                with connection:
                    connection.executescript("BEGIN IMMEDIATE;\n" + schema_sql(CATALOG_SCHEMA_VERSION))
                    identity = lifecycle._fresh_database_id()
                    epoch = lifecycle._fresh_epoch(connection, CATALOG_SCHEMA_VERSION, identity)
                    connection.execute("INSERT INTO database_metadata VALUES (1, ?, ?)", (identity, epoch))
                    _initialize_projection(connection)
            else:
                source = Path(source).resolve()
                _check_standalone_source(source)
                with lifecycle._read_snapshot(source) as original:
                    lifecycle.validate_v3_image(original)
                    lifecycle._copy_snapshot(original, connection)
                    with connection:
                        connection.execute("BEGIN IMMEDIATE")
                        _initialize_projection(connection)
                        lifecycle._verify_offline_rows(original, connection, CATALOG_SCHEMA_VERSION)
        yield target
