"""Private V5 reference images shared by offline lifecycle operations."""

from contextlib import closing, contextmanager
import os
from pathlib import Path
import sqlite3
import stat
from tempfile import TemporaryDirectory

from riskengine.db import lifecycle
from riskengine.db.connection import get_connection
from riskengine.db.evidence_validation import validate_evidence
from riskengine.db.private_v4 import _validate_legacy_projections, validate_private_v4_image
from riskengine.db.schema.loader import (
    PRIVATE_EVIDENCE_SCHEMA_VERSION, PRIVATE_PROJECTION_SCHEMA_VERSION, private_v4_schema_sql,
)


_EVIDENCE_DDL = Path(__file__).with_name("schema") / "private_v5_evidence.sql"


def private_v5_schema_sql() -> str:
    """Version-specific reference DDL. This is intentionally outside the managed loader."""
    return "\n".join((private_v4_schema_sql(), _EVIDENCE_DDL.read_text(encoding="utf-8"),
                      f"PRAGMA user_version = {PRIVATE_EVIDENCE_SCHEMA_VERSION};"))


def validate_private_v5_image(connection: sqlite3.Connection) -> int:
    """Validate a caller-held main-only snapshot with no TEMP objects."""
    try:
        databases = {name for _, name, _ in connection.execute("PRAGMA database_list")}
        # The shared catalog and projection validators use unqualified names.
        # Reject shadowing before they or any other image checks can run.
        if databases - {"main", "temp"}:
            raise lifecycle.DatabaseLifecycleError("Private V5 validation does not allow attached databases.")
        if "temp" in databases and connection.execute("SELECT 1 FROM temp.sqlite_schema LIMIT 1").fetchone():
            raise lifecycle.DatabaseLifecycleError("Private V5 validation does not allow TEMP schema objects.")
        if connection.execute("PRAGMA user_version").fetchone() != (PRIVATE_EVIDENCE_SCHEMA_VERSION,):
            raise lifecycle.DatabaseLifecycleError("Private evidence validation requires schema version 5.")
        if connection.execute("PRAGMA ignore_check_constraints").fetchone() != (0,):
            raise lifecycle.DatabaseLifecycleError("Private V5 validation requires SQLite CHECK constraints enabled.")
        if connection.execute("PRAGMA journal_mode").fetchone() != ("delete",):
            raise lifecycle.DatabaseLifecycleError("Private V5 requires a standalone rollback-journal image.")
        with closing(sqlite3.connect(":memory:")) as reference:
            reference.executescript(private_v5_schema_sql())
            if lifecycle._schema_objects(connection) != lifecycle._schema_objects(reference):
                raise lifecycle.DatabaseLifecycleError("Incompatible private V5 schema.")
        return _validate_v5_substrate(connection)[1]
    except (sqlite3.Error, UnicodeError):
        raise lifecycle.DatabaseLifecycleError("Private V5 image could not be read or validated.") from None
    except ValueError as error:
        if isinstance(error, lifecycle.DatabaseLifecycleError):
            raise
        raise lifecycle.DatabaseLifecycleError(f"Invalid private V5 evidence: {error}") from None


def _validate_v5_substrate(connection):
    """Validate inherited state after the caller checks the exact schema and namespace."""
    metadata = lifecycle.read_database_metadata(connection)
    lifecycle._validate_integrity(connection)
    lifecycle._validate_v3_catalog(connection)
    _validate_legacy_projections(connection)
    return metadata, validate_evidence(connection, metadata.active_write_epoch)


def _check_source(source: Path) -> tuple[int, int]:
    identity = lifecycle._source_identity(source)
    if (source.resolve() != source
            or getattr(source.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or any(os.path.lexists(p) for p in tuple(lifecycle._database_files(source))[1:])):
        raise lifecycle.DatabaseLifecycleError("Private V5 staging requires a canonical standalone V4 source.")
    with source.open("rb") as image:
        header = image.read(64)
    if (not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01"
            or int.from_bytes(header[60:64], "big") != PRIVATE_PROJECTION_SCHEMA_VERSION):
        raise lifecycle.DatabaseLifecycleError("Private V5 staging requires a standalone V4 source.")
    return identity


def _install_evidence_schema(connection: sqlite3.Connection) -> None:
    # executescript would commit the caller's transaction on this connection.
    statement = ""
    for line in _EVIDENCE_DDL.read_text(encoding="utf-8").splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ""
    if statement.strip():
        raise lifecycle.DatabaseLifecycleError("Incomplete private V5 schema statement.")
    connection.execute(f"PRAGMA user_version = {PRIVATE_EVIDENCE_SCHEMA_VERSION}")


@contextmanager
def private_v5_image(source: Path | None = None, *, scratch_root: Path | None = None):
    """Yield a disposable empty image or validated copy of a standalone V4 snapshot."""
    with TemporaryDirectory(prefix="riskengine-private-v5-", dir=scratch_root) as workspace:
        target = Path(workspace) / "evidence.db"
        with closing(get_connection(target)) as staged:
            if source is None:
                with staged:
                    staged.executescript("BEGIN IMMEDIATE;\n" + private_v4_schema_sql())
                    identity = lifecycle._fresh_database_id()
                    epoch = lifecycle._fresh_epoch(staged, PRIVATE_PROJECTION_SCHEMA_VERSION, identity)
                    staged.execute("INSERT INTO database_metadata VALUES (1, ?, ?)", (identity, epoch))
                    _install_evidence_schema(staged)
                    validate_private_v5_image(staged)
            else:
                source = Path(source).absolute()
                identity = _check_source(source)
                with lifecycle._read_snapshot(source) as original:
                    validate_private_v4_image(original)
                    lifecycle._copy_snapshot(original, staged)
                    with staged:
                        staged.execute("BEGIN IMMEDIATE")
                        _install_evidence_schema(staged)
                        validate_private_v5_image(staged)
                        lifecycle._verify_offline_rows(original, staged, PRIVATE_PROJECTION_SCHEMA_VERSION)
                        if _check_source(source) != identity:
                            raise lifecycle.DatabaseLifecycleError("Private V4 source changed during staging.")
        yield target
