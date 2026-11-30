"""Internal v2 receipt execution. Only trusted code defines commands and effects."""

from collections.abc import Callable, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
import math
import re
import sqlite3
from typing import Literal

from riskengine.db.application_transactions import Transaction, TransactionError, TransactionExecutor
from riskengine.db.application_writes import (
    BUSY_TIMEOUT_SECONDS, ApplicationWriteError, ApplicationWrites, _validate_receipt_database, v3_requires_recovery,
)
from riskengine.db.lifecycle import DatabaseLifecycleError, DatabaseMetadata
from riskengine.db.maintenance_lock import database_ownership


FINGERPRINT_VERSION = 1
MAX_ID = 2**63 - 1
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_LEDGER_COLUMNS = {
    "cash_flows": (("date", "date"), ("flow_type", "text"), ("amount", "number"), ("currency", "text"), ("source", "text")),
    "transactions": (
        ("instrument_id", "integer"), ("date", "date"), ("transaction_type", "text"),
        ("quantity", "number"), ("price", "number"), ("currency", "text"), ("source", "text"),
    ),
}
FieldKind = Literal["text", "date", "integer", "number"]


def _operation_id(value: bytes) -> bytes:
    if type(value) is not bytes or len(value) != 16 or not any(value):
        raise ValueError("Expected a nonzero 16-byte operation ID.")
    return value


def _portfolio_id(value: int) -> int:
    if type(value) is not int or not 0 < value <= MAX_ID:
        raise ValueError("Expected a positive SQLite portfolio ID.")
    return value


def _field_value(kind: FieldKind, value: object):
    """Return the bound value and its canonical representation."""
    if kind == "number":
        if type(value) is float and math.isfinite(value):
            numerator, denominator = value.as_integer_ratio()
            bound = numerator if denominator == 1 and -2**63 <= numerator <= MAX_ID else value
            return bound, [str(numerator), str(denominator)]
        if type(value) is int and -2**63 <= value <= MAX_ID and int(float(value)) == value:
            return value, [str(value), "1"]
    elif kind == "integer":
        if type(value) is int and -2**63 <= value <= MAX_ID:
            return value, str(value)
    elif type(value) is str and "\x00" not in value:
        value.encode("utf-8", errors="strict")
        if kind == "text" or date.fromisoformat(value).isoformat() == value:
            return value, value
    raise ValueError(f"Invalid {kind} command field.")


@dataclass(frozen=True)
class CommandDefinition:
    """Trusted operation-specific contract for one append-only ledger effect.

    Callers supply field values only. SQL identifiers come from the fixed ledger
    column list and all row values are bound parameters.
    """

    kind: str
    table: Literal["cash_flows", "transactions"]
    fields: tuple[tuple[str, FieldKind], ...]
    bind_values: Callable | None = None
    validate_before: Callable | None = None
    validate_after: Callable | None = None

    def __post_init__(self):
        if not _NAME.fullmatch(self.kind) or self.table not in _LEDGER_COLUMNS:
            raise ValueError("Unsupported durable command definition.")
        if sorted(self.fields) != sorted(_LEDGER_COLUMNS[self.table]):
            raise ValueError("Expected exactly the ledger columns and supported field types.")

    def _canonicalize(self, portfolio_id: int, values: Mapping) -> tuple[bytes, tuple]:
        _portfolio_id(portfolio_id)
        columns = _LEDGER_COLUMNS[self.table]
        if not isinstance(values, Mapping) or set(values) != {name for name, _ in columns}:
            raise ValueError("Unexpected or missing durable command fields.")
        canonical = []
        bound = []
        for name, kind in columns:
            value, encoded = _field_value(kind, values[name])
            canonical.append([name, kind, encoded])
            bound.append(value)
        payload = ["riskengine.operation", FINGERPRINT_VERSION, self.kind, str(portfolio_id), self.table, canonical]
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return sha256(encoded).digest(), (portfolio_id, *bound)

    def fingerprint(self, portfolio_id: int, values: Mapping) -> bytes:
        return self._canonicalize(portfolio_id, values)[0]

    def _apply(self, transaction: Transaction, parameters: tuple) -> int:
        columns = ("portfolio_id", *(name for name, _ in _LEDGER_COLUMNS[self.table]))
        bindings = ", ".join("?" for _ in columns)
        sql = f"INSERT INTO {self.table} ({', '.join(columns)}) VALUES ({bindings}) RETURNING id"
        return transaction._insert_receipted_effect(self.table, sql, parameters)


@dataclass(frozen=True)
class CommittedReceipt:
    operation_kind: str
    portfolio_id: int
    effect_id: int


def _require_scope(select, expected: DatabaseMetadata, portfolio_id: int, phase: str) -> None:
    rows = select("SELECT database_id, active_write_epoch FROM database_metadata WHERE singleton = 1", ())
    if rows != ((expected.database_id, expected.active_write_epoch),):
        raise TransactionError("stale_context", phase, "unknown")
    if not select("SELECT 1 FROM portfolios WHERE id = ?", (portfolio_id,)):
        raise TransactionError("portfolio_unavailable", phase, "unknown")


class DurableExecutor:
    """Private financial receipt boundary for startup-authorized managed targets."""

    def __init__(self, writes: ApplicationWrites, *, file_identity: tuple[int, int] | None = None,
                 reauthorize: Callable[[], None] | None = None):
        self._writes = writes
        self._executor = TransactionExecutor(writes)
        self._file_identity = file_identity
        self._reauthorize = reauthorize

    @contextmanager
    def _grant(self):
        with self._writes._connect_receipts(self._file_identity) as connection:
            yield connection

    def execute(
        self, command: CommandDefinition, *, expected: DatabaseMetadata, operation_id: bytes,
        portfolio_id: int, values: Mapping,
    ) -> CommittedReceipt:
        operation_id = _operation_id(operation_id)
        if type(expected) is not DatabaseMetadata or type(command) is not CommandDefinition:
            raise ValueError("Expected a database context and trusted command definition.")
        _portfolio_id(portfolio_id)
        bind_values = command.bind_values
        bound = command._canonicalize(portfolio_id, values) if bind_values is None else None
        key = (expected.active_write_epoch, operation_id)

        def operation(tx: Transaction):
            if self._reauthorize is not None:
                self._reauthorize()
            _require_scope(tx.execute, expected, portfolio_id, "operation")
            select = tx._select_for_receipts
            if bind_values is not None:
                derived = bind_values(select, portfolio_id, values)
                fingerprint, parameters = command._canonicalize(portfolio_id, derived)
            else:
                fingerprint, parameters = bound
            rows = tx.execute(
                "SELECT fingerprint, fingerprint_version, operation_kind, portfolio_id, effect_id "
                "FROM operation_receipts WHERE write_epoch = ? AND operation_id = ?", key,
            )
            signature = (fingerprint, FINGERPRINT_VERSION, command.kind, portfolio_id)
            if rows:
                if rows[0][:4] != signature:
                    raise TransactionError("operation_conflict", "operation", "unknown")
                return rows[0][-1]
            baseline = None
            if command.validate_before is not None:
                baseline = command.validate_before(select, parameters)
            effect_id = command._apply(tx, parameters)
            if type(effect_id) is not int or not 0 < effect_id <= MAX_ID:
                raise TransactionError("invalid_effect", "operation", "unknown")
            if command.validate_after is not None:
                command.validate_after(select, parameters, baseline)
            tx._record_operation_receipt((*key, *signature, effect_id))
            return effect_id

        effect_id = self._executor._run_granted(operation, self._grant, receipt_only=True)
        return CommittedReceipt(command.kind, portfolio_id, effect_id)

    def lookup(
        self, *, expected: DatabaseMetadata, operation_id: bytes, portfolio_id: int,
    ) -> CommittedReceipt | None:
        """None means no committed receipt is visible in this read snapshot."""
        _operation_id(operation_id)
        _portfolio_id(portfolio_id)
        if type(expected) is not DatabaseMetadata:
            raise ValueError("Expected a database context.")
        try:
            path = self._writes._target()
            with database_ownership(path):
                identity = self._writes._identity(path)
                if self._file_identity is not None and identity != self._file_identity:
                    raise TransactionError("stale_context", "lookup", "unknown")
                if v3_requires_recovery(path):
                    raise TransactionError("recovery_required", "lookup", "unknown")
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=BUSY_TIMEOUT_SECONDS)) as db:
                    if self._writes._identity(path) != identity:
                        raise ApplicationWriteError("file_identity")
                    db.execute("BEGIN")
                    _validate_receipt_database(db)
                    if self._reauthorize is not None:
                        self._reauthorize()

                    def select(sql, parameters):
                        return tuple(db.execute(sql, parameters).fetchall())

                    _require_scope(select, expected, portfolio_id, "lookup")
                    rows = select(
                        "SELECT operation_kind, portfolio_id, effect_id FROM operation_receipts "
                        "WHERE write_epoch = ? AND operation_id = ? AND portfolio_id = ?",
                        (expected.active_write_epoch, operation_id, portfolio_id),
                    )
                    return CommittedReceipt(*rows[0]) if rows else None
        except (ApplicationWriteError, DatabaseLifecycleError, OSError, sqlite3.Error) as error:
            reason = "lookup_unavailable"
            if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_READONLY_ROLLBACK:
                reason = "recovery_required"
            raise TransactionError(reason, "lookup", "unknown") from error
