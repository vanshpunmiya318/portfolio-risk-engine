"""Synchronous transaction boundary for authorized application mutations."""

from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from contextvars import ContextVar
import inspect
import sqlite3
from threading import get_ident
from typing import Literal, TypeVar

from riskengine.db.application_writes import ApplicationWriteError, ApplicationWrites
from riskengine.db.lifecycle import CATALOG_SCHEMA_VERSION


Outcome = Literal["not_started", "rolled_back", "unknown", "committed"]
Result = TypeVar("Result")
_active = ContextVar("application_transaction_active", default=False)
INSERT_PORTFOLIO = "INSERT INTO portfolios(name, currency) VALUES (?, ?) RETURNING id, name, currency"
RENAME_PORTFOLIO = "UPDATE portfolios SET name = ? WHERE id = ? RETURNING id, name, currency"
INSERT_CATALOG_INSTRUMENT = (
    "INSERT INTO instruments (id, ticker, name, asset_type, currency, sector, primary_source, catalog_origin) "
    "VALUES (?, ?, ?, ?, ?, ?, NULL, 'manual')"
)
INSERT_CATALOG_LISTING = (
    "INSERT INTO instrument_listings (instrument_id, venue_mic, display_symbol, listing_symbol_key, "
    "listing_reference, identity_status, verification_reference) VALUES (?, ?, ?, ?, ?, 'user_supplied', NULL)"
)
INSERT_CATALOG_RECEIPT = (
    "INSERT INTO instrument_catalog_receipts (write_epoch, operation_id, fingerprint, fingerprint_version, "
    "operation_kind, instrument_id) VALUES (?, ?, ?, 1, 'instrument_create', ?)"
)
_catalog_inserts = {
    INSERT_CATALOG_INSTRUMENT: "instruments",
    INSERT_CATALOG_LISTING: "instrument_listings",
    INSERT_CATALOG_RECEIPT: "instrument_catalog_receipts",
}
_data_actions = {
    sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_INSERT,
    sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_RECURSIVE,
}
_mutation_actions = (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)


class MutationRejected(ValueError):
    """An internal operation rejected its inputs or the current financial state."""


class TransactionError(RuntimeError):
    """Path-free diagnosis. Causes and secondary exceptions are internal."""

    def __init__(self, reason: str, phase: str, outcome: Outcome):
        self.reason = reason
        self.phase = phase
        self.outcome: Outcome = outcome
        self.secondary: list[tuple[str, BaseException]] = []
        super().__init__(f"Application transaction failed ({reason}).")

    def record_secondary(self, reason: str, error: BaseException) -> None:
        self.secondary.append((reason, error))
        self.add_note(f"Secondary transaction failure ({reason}).")


class Transaction:
    """SQL execution and eagerly fetched rows on the calling thread."""

    def __init__(self, connection: sqlite3.Connection, *, portfolio_only: bool = False,
                 receipt_only: bool = False, cash_only: bool = False, catalog_only: bool = False):
        self._connection: sqlite3.Connection | None = connection
        self._owner = get_ident()
        self._failure: BaseException | None = None
        self._denied_sql = False
        self._insert_table: str | None = None
        self._portfolio_only = portfolio_only
        self._receipt_only = receipt_only
        self._cash_only = cash_only
        self._catalog_only = catalog_only
        self._catalog_insert: str | None = None
        self._portfolio_statement = False
        self._selecting = False

    def _authorize_sql(self, action, arg1, arg2, database, trigger):
        if self._catalog_only and action in _mutation_actions:
            if (action != sqlite3.SQLITE_INSERT or arg1 != self._catalog_insert
                    or database != "main" or trigger is not None):
                self._denied_sql = True
                return sqlite3.SQLITE_DENY
        if action in _mutation_actions and (
            self._selecting or (self._receipt_only and self._insert_table is None)
        ):
            self._denied_sql = True
            return sqlite3.SQLITE_DENY
        if self._portfolio_only and action in _mutation_actions:
            if (not self._portfolio_statement or database != "main" or trigger is not None or arg1 != "portfolios"
                    or not (action == sqlite3.SQLITE_INSERT or (action == sqlite3.SQLITE_UPDATE and arg2 == "name"))):
                self._denied_sql = True
                return sqlite3.SQLITE_DENY
        if self._insert_table is not None and action in _mutation_actions:
            if action != sqlite3.SQLITE_INSERT or arg1 != self._insert_table or database != "main" or trigger is not None:
                self._denied_sql = True
                return sqlite3.SQLITE_DENY
        if action in _data_actions or (
            action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() != "load_extension"
        ):
            return sqlite3.SQLITE_OK
        self._denied_sql = True
        return sqlite3.SQLITE_DENY

    def _insert_receipted_effect(self, table: str, sql: str, parameters: Sequence) -> int:
        if table != "cash_flows" and (self._cash_only or table != "transactions"):
            raise TransactionError("forbidden_sql", "operation", "not_started")
        connection = self._connection
        if connection is None or get_ident() != self._owner:
            raise TransactionError("invalid_scope", "operation", "not_started")
        before = connection.total_changes
        self._insert_table = table
        try:
            rows = self.execute(sql, parameters)
        finally:
            self._insert_table = None
        if (
            connection.total_changes != before + 1 or len(rows) != 1 or len(rows[0]) != 1
            or type(rows[0][0]) is not int or not 0 < rows[0][0] <= 2**63 - 1
        ):
            raise TransactionError("invalid_effect", "operation", "rolled_back")
        return rows[0][0]

    def _record_operation_receipt(self, parameters: Sequence) -> None:
        self._insert_table = "operation_receipts"
        try:
            self.execute("INSERT INTO operation_receipts VALUES (?, ?, ?, ?, ?, ?, ?)", parameters)
        finally:
            self._insert_table = None

    def _select_for_receipts(self, sql: str, parameters: Sequence = ()) -> tuple[tuple, ...]:
        """Read-only selector for receipt grants, which disable statement caching."""
        if self._connection is None or get_ident() != self._owner:
            raise TransactionError("invalid_scope", "operation", "not_started")
        self._selecting = True
        try:
            return self.execute(sql, parameters)
        finally:
            self._selecting = False

    def execute(
        self, sql: str, parameters: Sequence | Mapping = (),
    ) -> tuple[tuple, ...]:
        """Execute one parameterized statement and materialize its rows."""
        connection = self._connection
        if connection is None or get_ident() != self._owner:
            raise TransactionError("invalid_scope", "operation", "not_started")
        if self._failure is not None:
            raise self._failure
        try:
            # SQLite can roll the transaction back itself (e.g. OR ROLLBACK).
            if not connection.in_transaction:
                raise TransactionError("transaction_ended", "operation", "rolled_back")
            self._portfolio_statement = sql in (INSERT_PORTFOLIO, RENAME_PORTFOLIO)
            self._catalog_insert = _catalog_inserts.get(sql) if self._catalog_only else None
            try:
                with closing(connection.execute(sql, parameters)) as cursor:
                    return tuple(cursor.fetchall())
            finally:
                self._portfolio_statement = False
                self._catalog_insert = None
        except BaseException as error:
            self._failure = error
            raise


def _validate_result(value: object) -> None:
    if type(value) in (type(None), bool, int, float, str, bytes):
        return
    if type(value) in (list, tuple):
        for item in value:
            _validate_result(item)
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for item in value.values():
            _validate_result(item)
        return
    if inspect.iscoroutine(value):
        value.close()
    raise TransactionError("invalid_result", "operation", "not_started")


def _failure_reason(error: BaseException, phase: str, denied_sql: bool) -> str:
    if isinstance(error, TransactionError):
        return error.reason
    if denied_sql:
        return "forbidden_sql"
    if isinstance(error, MutationRejected):
        return "validation_rejected"
    if isinstance(error, sqlite3.Error):
        code = getattr(error, "sqlite_errorcode", 0)
        if code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return "lock_contention"
        if phase == "operation":
            return "constraint_violation" if isinstance(error, sqlite3.IntegrityError) else "statement_failure"
    return f"{phase}_failure"


def _run(connection: sqlite3.Connection, operation: Callable[[Transaction], Result], *,
         portfolio_only: bool = False, receipt_only: bool = False, catalog_only: bool = False) -> Result:
    phase = "begin"
    scope = None
    try:
        connection.execute("BEGIN IMMEDIATE")
        phase = "operation"
        cash_only = receipt_only and connection.execute("PRAGMA user_version").fetchone() == (CATALOG_SCHEMA_VERSION,)
        scope = Transaction(connection, portfolio_only=portfolio_only, receipt_only=receipt_only,
                            cash_only=cash_only, catalog_only=catalog_only)
        connection.set_authorizer(scope._authorize_sql)
        try:
            result = operation(scope)
        finally:
            scope._connection = None
        if scope._failure is not None:
            raise scope._failure
        _validate_result(result)
        if not connection.in_transaction:
            raise TransactionError("transaction_ended", phase, "rolled_back")
        connection.set_authorizer(None)
        phase = "commit"
        connection.execute("COMMIT")
    except BaseException as error:
        first_statement_error = scope._failure if scope is not None else None
        primary = first_statement_error if isinstance(error, Exception) and first_statement_error else error
        failure = TransactionError(
            _failure_reason(primary, phase, scope is not None and scope._denied_sql),
            phase,
            "unknown",
        )
        if primary is not error:
            failure.record_secondary("operation_failure", error)
        try:
            if connection.in_transaction:
                connection.set_authorizer(None)
                connection.execute("ROLLBACK")
                if connection.in_transaction:
                    raise RuntimeError("SQLite transaction remained active after rollback.")
                failure.outcome = "rolled_back"
            elif phase == "begin":
                failure.outcome = "not_started"
            elif phase == "operation":
                # Callback SQL cannot commit. An inactive transaction here was rolled back.
                failure.outcome = "rolled_back"
        except BaseException as rollback_error:
            failure.record_secondary("rollback_failure", rollback_error)
        if not isinstance(primary, Exception):
            primary.add_note(f"Application transaction outcome: {failure.outcome}.")
            for note in getattr(failure, "__notes__", ()):
                primary.add_note(note)
            if primary is error:
                raise
            raise primary
        raise failure from primary
    return result


class TransactionExecutor:
    """Acquire a fresh managed connection and own its write transaction."""

    def __init__(self, writes: ApplicationWrites):
        self._writes = writes

    @property
    def writes_configured(self) -> bool:
        """Report configured eligibility. Every mutation still checks the database."""
        return self._writes.managed is not None and self._writes.denial_reason is None

    def probe(self, identity: tuple[int, int]) -> None:
        self._writes.probe(identity)

    def probe_portfolios(self, identity: tuple[int, int]) -> None:
        self._writes._probe_portfolios(identity)

    def run_portfolio(self, operation: Callable[[Transaction], Result], *, expected_identity: tuple[int, int]) -> Result:
        return self._run_granted(operation, lambda: self._writes._connect_portfolios(expected_identity), portfolio_only=True)

    def run(self, operation: Callable[[Transaction], Result], *,
            expected_identity: tuple[int, int] | None = None) -> Result:
        def acquire():
            if expected_identity is None:
                return self._writes.connect()
            return self._writes.connect(expected_identity=expected_identity)

        return self._run_granted(operation, acquire)

    def _run_granted(self, operation: Callable[[Transaction], Result], acquire, *,
                     portfolio_only: bool = False, receipt_only: bool = False, catalog_only: bool = False) -> Result:
        if _active.get():
            raise TransactionError("nested_execution", "operation", "not_started")
        if inspect.iscoroutinefunction(operation) or inspect.isasyncgenfunction(operation):
            raise TransactionError("async_operation", "operation", "not_started")
        token = _active.set(True)
        primary = None
        acquired = False
        try:
            try:
                with acquire() as connection:
                    acquired = True
                    try:
                        result = _run(connection, operation, portfolio_only=portfolio_only,
                                      receipt_only=receipt_only, catalog_only=catalog_only)
                    except BaseException as error:
                        # Close outside exception propagation so close cannot mask this error.
                        primary = error
            except BaseException as error:
                if primary is not None:
                    if isinstance(primary, TransactionError):
                        primary.record_secondary("cleanup_failure", error)
                    else:
                        primary.add_note("Secondary transaction failure (cleanup_failure).")
                elif not isinstance(error, Exception):
                    if acquired:
                        error.add_note("Application transaction outcome: committed.")
                    raise
                elif acquired:
                    raise TransactionError("cleanup_failure", "cleanup", "committed") from error
                elif isinstance(error, ApplicationWriteError):
                    reason = error.reason
                    if reason not in ("connection_failure", "lock_contention", "recovery_required"):
                        reason = "authorization_denied"
                    failure = TransactionError(reason, "acquire", "not_started")
                    cleanup = getattr(error, "cleanup_error", None) or getattr(error.__cause__, "cleanup_error", None)
                    if cleanup is not None:
                        failure.record_secondary("cleanup_failure", cleanup)
                    raise failure from error
                else:
                    raise TransactionError("connection_failure", "acquire", "not_started") from error
            if primary is not None:
                raise primary
            return result
        finally:
            _active.reset(token)
