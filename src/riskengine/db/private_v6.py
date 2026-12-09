"""Private, disposable V6 schema foundation. No managed admission or writers."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3
import stat
from tempfile import TemporaryDirectory

from riskengine.db import lifecycle
from riskengine.db.assessment_storage import (
    AssessmentError, WorkBudget, inspect_record, verify_record,
)
from riskengine.db.connection import get_connection
from riskengine.db.private_v5 import (
    _validate_v5_substrate, private_v5_image, private_v5_schema_sql,
    validate_private_v5_image,
)


_DDL = Path(__file__).with_name("schema") / "private_v6_assessments.sql"
_TABLES = ("corporate_action_assessments", "corporate_action_assessment_mappings",
           "corporate_action_assessment_observations")


@dataclass(frozen=True)
class Verification:
    assurance: str
    assessments: int
    assessment_id: bytes | None = None
    activation_authorized: bool = False


def private_v6_schema_sql():
    return private_v5_schema_sql() + "\n" + _DDL.read_text(encoding="utf-8") + "\nPRAGMA user_version = 6;"


def _require_structure(connection):
    if not connection.in_transaction:
        raise AssessmentError("incompatible_image", "caller snapshot required")
    schemas = {name for _, name, _ in connection.execute("PRAGMA database_list")}
    if schemas - {"main", "temp"}:
        raise AssessmentError("incompatible_image", "attached databases")
    if "temp" in schemas and connection.execute("SELECT 1 FROM temp.sqlite_schema LIMIT 1").fetchone():
        raise AssessmentError("incompatible_image", "TEMP objects")
    for pragma, wanted in (("user_version", 6), ("journal_mode", "delete"), ("ignore_check_constraints", 0)):
        if connection.execute(f"PRAGMA main.{pragma}").fetchone() != (wanted,):
            raise AssessmentError("incompatible_image", pragma)
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(private_v6_schema_sql())
        if lifecycle._schema_objects(connection) != lifecycle._schema_objects(reference):
            raise AssessmentError("incompatible_image", "exact V6 schema")


def _substrate(connection):
    try:
        _require_structure(connection)
        return _validate_v5_substrate(connection)
    except AssessmentError:
        raise
    except (sqlite3.Error, ValueError, UnicodeError) as error:
        raise AssessmentError("incompatible_image", str(error)) from None


def validate_private_v6_image(connection, work_budget=None):
    """Verify the default empty-only V6 profile in the caller's snapshot."""
    _substrate(connection)
    WorkBudget(work_budget)
    if any(connection.execute(f"SELECT 1 FROM main.{table} LIMIT 1").fetchone() for table in _TABLES):
        raise AssessmentError("admission_refused", "default profile requires empty assessment tables")
    return Verification("private_image_verified_empty", 0)


class _OfflineFixtureConnection(sqlite3.Connection):
    """Connection factory reserved for the external offline test adapter."""

    def __init__(self, *args, **kwargs):
        # The authorizer runs when SQLite prepares a statement. Prepare every
        # transaction start, even when its SQL text was used before.
        kwargs["cached_statements"] = 0
        super().__init__(*args, **kwargs)
        self._snapshot_generation = 0
        self.set_authorizer(self._observe_transaction_start)

    def _observe_transaction_start(self, action, operation, name, database, source):
        # A SAVEPOINT can start an outer transaction or nest in one.
        if (operation == "BEGIN" and action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT)
                and not self.in_transaction):
            self._snapshot_generation += 1
        return sqlite3.SQLITE_OK


@dataclass
class _OfflineFixtureContext:
    connection: _OfflineFixtureConnection
    generation: int
    active: bool = True

    def snapshot_is_current(self):
        if not self.active or self.generation != self.connection._snapshot_generation:
            return False
        try:
            return self.connection.in_transaction
        except sqlite3.ProgrammingError:  # Closed connection.
            return False


@contextmanager
def _offline_fixture_context(connection):
    if type(connection) is not _OfflineFixtureConnection or not connection.in_transaction:
        raise AssessmentError("admission_refused", "active external fixture connection required")
    context = _OfflineFixtureContext(connection, connection._snapshot_generation)
    try:
        yield context
    finally:
        context.active = False


def _verify_offline_fixture(connection, context, *, assessment_id=None, work_budget=None):
    """Internal entry for the test-owned external adapter, never selected by SQL."""
    if (type(connection) is not _OfflineFixtureConnection or type(context) is not _OfflineFixtureContext
            or context.connection is not connection):
        raise AssessmentError("admission_refused", "external fixture context required")
    if not context.snapshot_is_current():
        raise AssessmentError("admission_refused", "external fixture snapshot expired")
    metadata, revision = _substrate(connection)
    budget = WorkBudget(work_budget)
    if assessment_id is not None:
        if type(assessment_id) is not bytes or len(assessment_id) != 32:
            raise AssessmentError("invalid_reference", "assessment identity")
        verify_record(connection, assessment_id, metadata, revision, budget)
        return Verification("private_fixture_record_verified", 1, assessment_id)
    count = 0
    key = b""
    while row := connection.execute(
        "SELECT assessment_id FROM main.corporate_action_assessments "
        "WHERE assessment_id > ? ORDER BY assessment_id LIMIT 1", (key,)
    ).fetchone():
        key, = row
        verify_record(connection, key, metadata, revision, budget)
        count += 1
    if not count:
        raise AssessmentError("admission_refused", "fixture image requires an assessment")
    return Verification("private_fixture_image_verified", count)


def inspect_private_v6_record(connection, assessment_id):
    """Return bounded bytes and hash comparisons, without replay or admission."""
    _require_structure(connection)
    return inspect_record(connection, assessment_id)


def _source_identity(path):
    identity = lifecycle._source_identity(path)
    if (not path.is_absolute() or path.resolve() != path
            or getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or any(os.path.lexists(p) for p in tuple(lifecycle._database_files(path))[1:])):
        raise AssessmentError("incompatible_image", "canonical standalone V5 source required")
    with path.open("rb") as image:
        header = image.read(64)
    if (not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01"
            or int.from_bytes(header[60:64], "big") != 5):
        raise AssessmentError("incompatible_image", "standalone V5 source required")
    return identity


def _install_schema(connection):
    statement = ""
    for line in _DDL.read_text(encoding="utf-8").splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ""
    if statement.strip():
        raise AssessmentError("incompatible_image", "incomplete V6 DDL")
    connection.execute("PRAGMA user_version = 6")


@contextmanager
def private_v6_image(source=None, *, scratch_root=None):
    """Yield a validated private image, with empty assessment tables."""
    if source is None:
        with private_v5_image(scratch_root=scratch_root) as empty:
            with private_v6_image(empty, scratch_root=scratch_root) as image:
                yield image
        return
    source = Path(source)
    identity = _source_identity(source)
    with TemporaryDirectory(prefix="riskengine-private-v6-", dir=scratch_root) as workspace:
        target = Path(workspace) / "assessments.db"
        with lifecycle._read_snapshot(source) as original, closing(get_connection(target)) as staged:
            validate_private_v5_image(original)
            lifecycle._copy_snapshot(original, staged)
            with staged:
                staged.execute("BEGIN IMMEDIATE")
                _install_schema(staged)
                validate_private_v6_image(staged)
                lifecycle._verify_offline_rows(original, staged, 5)
                if _source_identity(source) != identity:
                    raise AssessmentError("incompatible_image", "source changed during staging")
        yield target
