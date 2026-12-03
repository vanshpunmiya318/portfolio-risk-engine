"""Internal V3 catalog command execution and scoped durable acknowledgement."""

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
import sqlite3
from typing import Literal

from riskengine.db.application_transactions import (
    INSERT_CATALOG_INSTRUMENT, INSERT_CATALOG_LISTING, INSERT_CATALOG_RECEIPT,
    Transaction, TransactionError, TransactionExecutor,
)
from riskengine.db.application_writes import (
    BUSY_TIMEOUT_SECONDS, ApplicationWriteError, ApplicationWrites, _require_catalog_header,
    _validate_receipt_lookup, v3_requires_recovery,
)
from riskengine.db.catalog_commands import (
    CATALOG_DOMAIN, CATALOG_FINGERPRINT_VERSION, CATALOG_KIND, MAX_CATALOG_ID, InstrumentCreate,
)
from riskengine.db.lifecycle import DatabaseLifecycleError, DatabaseMetadata
from riskengine.db.maintenance_lock import database_ownership
from riskengine.db.operation_receipts import _operation_id


@dataclass(frozen=True, slots=True)
class CatalogBinding:
    metadata: DatabaseMetadata
    operation_id: bytes
    domain: Literal["riskengine.catalog"] = CATALOG_DOMAIN

    def __post_init__(self) -> None:
        if type(self.metadata) is not DatabaseMetadata or type(self.domain) is not str or self.domain != CATALOG_DOMAIN:
            raise ValueError("Expected a catalog operation binding.")
        _operation_id(self.operation_id)

    @property
    def key(self) -> tuple[bytes, bytes]:
        return self.metadata.active_write_epoch, self.operation_id


@dataclass(frozen=True, slots=True)
class CatalogResult:
    status: Literal["committed", "already_exists_exact"]
    instrument_id: int


class CatalogBindingMismatch(TransactionError):
    """Retain the C1 stale-context contract with a transport-safe diagnostic."""

    def __init__(self, phase: str, binding_reason: Literal["stale_database_id", "stale_write_epoch"]):
        super().__init__("stale_context", phase, "unknown")
        self.binding_reason = binding_reason


_RECEIPT = (
    "SELECT fingerprint, fingerprint_version, operation_kind, instrument_id FROM instrument_catalog_receipts "
    "WHERE write_epoch = ? AND operation_id = ?"
)
_LISTING = """
    SELECT i.id, l.display_symbol, i.name, i.asset_type, i.currency, i.sector, l.listing_reference,
           i.catalog_origin, i.primary_source, l.identity_status, l.verification_reference,
           EXISTS (SELECT 1 FROM instrument_provider_mappings AS m WHERE m.instrument_id = i.id)
    FROM instrument_listings AS l JOIN instruments AS i ON i.id = l.instrument_id
    WHERE l.venue_mic = ? AND l.listing_symbol_key = ?
"""


def _allocate_identity(tx: Transaction, command: InstrumentCreate) -> tuple[int, str]:
    rows = tx.execute("""
        SELECT i.id, i.ticker,
               i.catalog_origin = 'inherited_unknown' AND l.instrument_id IS NULL
        FROM instruments AS i LEFT JOIN instrument_listings AS l ON l.instrument_id = i.id
    """)
    occupied = set()
    highest_id = 0
    for identity, ticker, unresolved in rows:
        highest_id = max(highest_id, identity)
        if type(ticker) is not str:
            continue  # A legacy non-text key is not a reviewed symbol.
        normalized = ticker.strip().upper()
        if unresolved and normalized == command.listing_symbol_key:
            raise TransactionError("inherited_identity_ambiguous", "operation", "unknown")
        occupied.add(normalized)
    identity = highest_id + 1
    if identity > MAX_CATALOG_ID:
        raise TransactionError("instrument_id_exhausted", "operation", "unknown")
    candidate = f"{command.venue_mic}:{command.listing_symbol_key}"
    if candidate not in occupied:
        return identity, candidate
    fallback = f"{candidate}:I{identity}"
    ticker = fallback
    serial = 1
    while ticker in occupied:
        ticker = f"{fallback}:N{serial}"
        serial += 1
    return identity, ticker


class CatalogExecutor:
    """Trusted database-wide grant with a mandatory current authorization check."""

    def __init__(self, writes: ApplicationWrites, *, file_identity: tuple[int, int],
                 reauthorize: Callable[[], bool]):
        if (type(file_identity) is not tuple or len(file_identity) != 2
                or any(type(part) is not int or part < 0 for part in file_identity) or not file_identity[1]
                or not callable(reauthorize)):
            raise ValueError("Expected an authorized catalog target and physical identity.")
        self._writes = writes
        self._executor = TransactionExecutor(writes)
        self._file_identity = file_identity
        self._reauthorize = reauthorize

    def _require_scope(self, select, binding: CatalogBinding, phase: str) -> None:
        if self._reauthorize() is not True:
            raise TransactionError("authorization_denied", phase, "unknown")
        rows = select("SELECT database_id, active_write_epoch FROM database_metadata WHERE singleton = 1", ())
        if len(rows) != 1 or rows[0][0] != binding.metadata.database_id:
            raise CatalogBindingMismatch(phase, "stale_database_id")
        if rows[0][1] != binding.metadata.active_write_epoch:
            raise CatalogBindingMismatch(phase, "stale_write_epoch")

    def execute(self, command: InstrumentCreate, *, binding: CatalogBinding) -> CatalogResult:
        if type(command) is not InstrumentCreate or type(binding) is not CatalogBinding:
            raise ValueError("Expected a validated instrument creation command and binding.")
        fingerprint = command.fingerprint()

        def operation(tx: Transaction):
            self._require_scope(tx.execute, binding, "operation")
            receipt = tx.execute(_RECEIPT, binding.key)
            if receipt:
                if receipt[0][:3] != (fingerprint, CATALOG_FINGERPRINT_VERSION, CATALOG_KIND):
                    raise TransactionError("operation_conflict", "operation", "unknown")
                return "committed", receipt[0][3]

            listing = tx.execute(_LISTING, (command.venue_mic, command.listing_symbol_key))
            if listing:
                identity, *details = listing[0]
                exact = [
                    command.display_symbol, command.name, command.asset_type, command.currency,
                    command.sector, command.listing_reference, "manual", None, "user_supplied", None, 0,
                ]
                if details == exact:
                    return "already_exists_exact", identity
                raise TransactionError("listing_conflict", "operation", "unknown")

            identity, ticker = _allocate_identity(tx, command)
            tx.execute(INSERT_CATALOG_INSTRUMENT, (
                identity, ticker, command.name, command.asset_type, command.currency, command.sector,
            ))
            tx.execute(INSERT_CATALOG_LISTING, (
                identity, command.venue_mic, command.display_symbol, command.listing_symbol_key,
                command.listing_reference,
            ))
            tx.execute(INSERT_CATALOG_RECEIPT, (*binding.key, fingerprint, identity))
            return "committed", identity

        return CatalogResult(*self._executor._run_granted(
            operation, lambda: self._writes._connect_catalog(self._file_identity), catalog_only=True,
        ))

    def lookup(self, *, binding: CatalogBinding) -> CatalogResult | None:
        """A missing result describes the current read snapshot only."""
        if type(binding) is not CatalogBinding:
            raise ValueError("Expected a catalog operation binding.")
        try:
            path = self._writes._target()
            with database_ownership(path):
                if self._writes._identity(path) != self._file_identity:
                    raise TransactionError("stale_context", "lookup", "unknown")
                _require_catalog_header(path, read_only=True)
                if v3_requires_recovery(path):
                    raise TransactionError("recovery_required", "lookup", "unknown")
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=BUSY_TIMEOUT_SECONDS)) as db:
                    if self._writes._identity(path) != self._file_identity:
                        raise TransactionError("stale_context", "lookup", "unknown")
                    db.execute("BEGIN")
                    _validate_receipt_lookup(db, catalog=True)
                    self._require_scope(lambda sql, args: tuple(db.execute(sql, args)), binding, "lookup")
                    row = db.execute(
                        "SELECT instrument_id FROM instrument_catalog_receipts WHERE write_epoch = ? AND operation_id = ?",
                        binding.key,
                    ).fetchone()
                    return CatalogResult("committed", row[0]) if row else None
        except (ApplicationWriteError, DatabaseLifecycleError, OSError, sqlite3.Error) as error:
            reason = "recovery_required" if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_READONLY_ROLLBACK else "lookup_unavailable"
            raise TransactionError(reason, "lookup", "unknown") from error
