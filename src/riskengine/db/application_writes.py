"""Connection boundary for future protected local mutation services."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import stat

from riskengine.db.lifecycle import (
    CATALOG_READ_VERSIONS, CATALOG_SCHEMA_VERSION, FINANCIAL_RECEIPT_VERSIONS,
    PRIVATE_PROJECTION_SCHEMA_VERSION,
    SCHEMA_VERSION,
    DatabaseLifecycleError,
    _database_files,
    _source_identity,
    _validate,
    managed_database_path,
    read_database_metadata,
    validate_offline_image,
    validate_structure,
    validate_v3_application_structure, validate_v3_image,
)


BUSY_TIMEOUT_SECONDS = 2
_TRANSACTION_OPTIONS = {"isolation_level": None}
if hasattr(sqlite3, "LEGACY_TRANSACTION_CONTROL"):
    # Keep explicit BEGIN/COMMIT semantics if Python changes its default.
    _TRANSACTION_OPTIONS["autocommit"] = sqlite3.LEGACY_TRANSACTION_CONTROL


def _close_after_failure(connection: sqlite3.Connection, primary: BaseException) -> None:
    try:
        connection.close()
    except BaseException as error:
        primary.add_note("Secondary SQLite connection cleanup failure.")
        primary.cleanup_error = error


@contextmanager
def _closing(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        yield connection
    except BaseException as error:
        _close_after_failure(connection, error)
        raise
    else:
        connection.close()


class ApplicationWriteError(RuntimeError):
    """Internal failure with a stable reason and no path in its public text."""

    def __init__(self, reason: str):
        self.reason = reason
        message = f"Application database write unavailable ({reason})."
        if reason == "recovery_required":
            message += " SQLite requires rollback journal recovery before the database can be validated."
        super().__init__(message)


def require_no_rollback_sidecar(database: Path) -> None:
    """Refuse a rollback journal that the read-only probe could not classify as hot."""
    journal = database.with_name(database.name + "-journal")
    try:
        journal.lstat()
    except FileNotFoundError:
        return
    # During process exit, SQLite can release the ownership and data locks
    # separately. A live journal can become hot after the read-only probe.
    raise ApplicationWriteError("lock_contention")


def v3_requires_recovery(database: Path) -> bool:
    """Reject unexpected V3/V4 journal state before opening SQLite."""
    with database.open("rb") as stream:
        header = stream.read(64)
    if len(header) != 64 or int.from_bytes(header[60:64], "big") not in CATALOG_READ_VERSIONS:
        return False
    from riskengine.db.maintenance_lock import exists, pending_path, sidecars

    return header[18:20] != b"\x01\x01" or exists(pending_path(database)) or bool(sidecars(database))


def _require_catalog_header(database: Path, *, read_only: bool = False) -> None:
    # Reject unsupported WAL images before SQLite can open them and create sidecars.
    with database.open("rb") as stream:
        header = stream.read(64)
    if (len(header) != 64 or header[:16] != b"SQLite format 3\x00"
            or int.from_bytes(header[60:64], "big") not in (
                CATALOG_READ_VERSIONS if read_only else (CATALOG_SCHEMA_VERSION,)
            )):
        raise ApplicationWriteError("incompatible_schema")


@dataclass(frozen=True, init=False)
class ApplicationWrites:
    """Startup-selected database and explicit authorization, with no request inputs."""

    selected: Path
    managed: Path | None
    denial_reason: str | None

    def __init__(
        self, selected: Path, selection_mode: str, *, protected: bool, data_root: str | None
    ) -> None:
        managed, denial_reason = self._authorize(selected, selection_mode, protected, data_root)
        object.__setattr__(self, "selected", selected)
        object.__setattr__(self, "managed", managed)
        object.__setattr__(self, "denial_reason", denial_reason)

    @staticmethod
    def _authorize(
        selected: Path, selection_mode: str, protected: bool, data_root: str | None
    ) -> tuple[Path | None, str | None]:
        if not protected:
            return None, "operating_mode"
        if selection_mode == "demo":
            return None, "demo"
        if selection_mode == "historical":
            return None, "protected_target"
        if selection_mode != "override" or not data_root:
            return None, "ineligible_target"
        try:
            managed = managed_database_path(None if data_root == "default" else Path(data_root))
        except (OSError, RuntimeError, ValueError):
            return None, "ineligible_target"
        if selected != managed:
            return None, "ineligible_target"
        return managed, None

    @staticmethod
    def _identity(path: Path) -> tuple[int, int]:
        try:
            resolved = path.resolve()
        except RuntimeError as error:
            raise ApplicationWriteError("file_identity") from error
        if resolved != path:
            raise ApplicationWriteError("protected_target")
        for database_file in _database_files(path):
            try:
                metadata = database_file.lstat()
            except FileNotFoundError:
                if database_file == path:
                    raise ApplicationWriteError("missing_target") from None
                continue
            if getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ApplicationWriteError("protected_target")
            if not stat.S_ISREG(metadata.st_mode):
                raise ApplicationWriteError("protected_target")
            try:
                identity = _source_identity(database_file)
            except DatabaseLifecycleError as error:
                raise ApplicationWriteError("file_identity") from error
            if database_file == path:
                database_identity = identity
        return database_identity

    @staticmethod
    def _validate(connection: sqlite3.Connection) -> None:
        if connection.execute("PRAGMA user_version").fetchone() != (SCHEMA_VERSION,):
            raise ApplicationWriteError("schema_version")
        try:
            validate_structure(connection)
        except DatabaseLifecycleError as error:
            raise ApplicationWriteError("incompatible_schema") from error

    def probe(self, expected_identity: tuple[int, int] | None = None) -> tuple[Path, tuple[int, int]]:
        """Check write prerequisites without opening a writable SQLite connection."""
        return self._probe(expected_identity, self._validate)

    def _target(self) -> Path:
        path = self.managed
        if self.denial_reason or path is None:
            raise ApplicationWriteError(self.denial_reason or "ineligible_target")
        if self.selected != path:
            raise ApplicationWriteError("ineligible_target")
        return path

    def _probe(self, expected_identity, validate, *, catalog_only=False):
        path = self._target()
        try:
            identity = self._identity(path)
            if expected_identity is not None and identity != expected_identity:
                raise ApplicationWriteError("file_identity")
            # Windows Path equality folds case, including on case-sensitive directories.
            if str(self.selected) != str(path) and self._identity(self.selected) != identity:
                raise ApplicationWriteError("file_identity")
            if catalog_only:
                _require_catalog_header(path)
            if v3_requires_recovery(path):
                raise ApplicationWriteError("recovery_required")
            try:
                with _closing(sqlite3.connect(
                    path.as_uri() + "?mode=ro", uri=True, timeout=BUSY_TIMEOUT_SECONDS, **_TRANSACTION_OPTIONS,
                )) as probe:
                    if self._identity(path) != identity:
                        raise ApplicationWriteError("file_identity")
                    validate(probe)
            except sqlite3.Error as error:
                if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_READONLY_ROLLBACK:
                    raise ApplicationWriteError("recovery_required") from error
                raise
            # Test OS permission without changing bytes or opening SQLite in write mode.
            with path.open("r+b"):
                pass
            if self._identity(path) != identity:
                raise ApplicationWriteError("file_identity")
        except (sqlite3.Error, OSError) as error:
            raise ApplicationWriteError("connection_failure") from error
        return path, identity

    def connect(self, *, expected_identity: tuple[int, int] | None = None):
        return self._connect(expected_identity, self._validate)

    def _connect_receipts(self, identity=None):
        """Private grant for the receipt engine. Reauthorize each effect statement."""
        return self._connect(identity, _validate_receipt_database, probe=_probe_receipt_database, cached_statements=0)

    def _connect_catalog(self, identity):
        return self._connect(identity, _validate_catalog_database,
                             probe=_probe_catalog_database, catalog_only=True, cached_statements=0)

    def probe_catalog(self, identity):
        """Return validated metadata for advisory catalog availability."""
        metadata = None

        def validate(connection):
            nonlocal metadata
            connection.execute("BEGIN")
            _validate_catalog_database(connection)
            metadata = read_database_metadata(connection)

        self._probe(identity, validate, catalog_only=True)
        return metadata

    def probe_receipts(self, identity):
        """Check receipt write eligibility without opening a writable connection."""
        return self._probe(identity, _probe_receipt_database)

    def _probe_portfolios(self, identity):
        return self._probe(identity, lambda db: self._validate_portfolios(db, advisory=True))

    def _connect_portfolios(self, identity):
        return self._connect(identity, self._validate_portfolios,
                             probe=self._validate_portfolio_advisory, cached_statements=0)

    def _validate_portfolio_advisory(self, connection):
        self._validate_portfolios(connection, advisory=True)

    def _validate_portfolios(self, connection, *, advisory=False):
        if connection.execute("PRAGMA user_version").fetchone()[0] in FINANCIAL_RECEIPT_VERSIONS:
            _validate_receipt_database(connection, advisory=advisory)
        else:
            self._validate(connection)

    @contextmanager
    def _connect(self, expected_identity, validate, *, probe=None, **options) -> Iterator[sqlite3.Connection]:
        from riskengine.db.maintenance_lock import application_database_ownership

        # Serialize cooperating writers before probing for hot journals. Keep
        # the reservation until the data connection has committed or closed.
        with application_database_ownership(self._target(), writer=True):
            yield from self._open_connection(expected_identity, validate, probe=probe, **options)

    def _open_connection(self, expected_identity, validate, *, probe=None, catalog_only=False,
                         **options) -> Iterator[sqlite3.Connection]:
        if catalog_only:
            path, identity = self._probe(expected_identity, probe or validate, catalog_only=True)
        else:
            path, identity = self._probe(expected_identity, probe or validate)
        connection = None
        try:
            try:
                require_no_rollback_sidecar(path)
                connection = sqlite3.connect(
                    path.as_uri() + "?mode=rw", uri=True, timeout=BUSY_TIMEOUT_SECONDS,
                    **_TRANSACTION_OPTIONS, **options,
                )
                if self._identity(path) != identity:
                    raise ApplicationWriteError("file_identity")
                connection.execute("PRAGMA foreign_keys = ON")
                if connection.execute("PRAGMA foreign_keys").fetchone() != (1,):
                    raise ApplicationWriteError("connection_failure")
                validate(connection)
            except (sqlite3.Error, OSError) as error:
                raise ApplicationWriteError("connection_failure") from error
            yield connection
        except BaseException as error:
            if connection is not None:
                _close_after_failure(connection, error)
            raise
        else:
            if connection is not None:
                connection.close()


def _probe_receipt_database(connection: sqlite3.Connection) -> None:
    _validate_receipt_database(connection, advisory=True)


def _probe_catalog_database(connection: sqlite3.Connection) -> None:
    try:
        validate_v3_application_structure(connection)
    except DatabaseLifecycleError as error:
        raise ApplicationWriteError("incompatible_schema") from error


def _validate_catalog_database(connection: sqlite3.Connection) -> None:
    if connection.execute("PRAGMA user_version").fetchone() != (CATALOG_SCHEMA_VERSION,):
        raise ApplicationWriteError("incompatible_schema")
    _validate_receipt_database(connection)


def _validate_receipt_lookup(connection: sqlite3.Connection, *, catalog: bool = False) -> None:
    if connection.execute("PRAGMA user_version").fetchone() == (PRIVATE_PROJECTION_SCHEMA_VERSION,):
        try:
            validate_offline_image(connection)
        except DatabaseLifecycleError as error:
            raise ApplicationWriteError("incompatible_schema") from error
    else:
        (_validate_catalog_database if catalog else _validate_receipt_database)(connection)


def _validate_receipt_database(connection: sqlite3.Connection, *, advisory: bool = False) -> None:
    version, = connection.execute("PRAGMA user_version").fetchone()
    if version == 0:
        raise ApplicationWriteError("legacy_schema")
    if version == SCHEMA_VERSION:
        raise ApplicationWriteError("schema_version")
    if version not in FINANCIAL_RECEIPT_VERSIONS:
        raise ApplicationWriteError("incompatible_schema")
    try:
        if version == CATALOG_SCHEMA_VERSION:
            if advisory:
                validate_v3_application_structure(connection)
            else:
                if connection.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                    raise DatabaseLifecycleError("Unexpected journal mode for V3.")
                validate_v3_image(connection)
        else:
            _validate(connection)
    except DatabaseLifecycleError as error:
        raise ApplicationWriteError("incompatible_schema") from error
