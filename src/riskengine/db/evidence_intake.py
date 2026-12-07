"""Offline synthetic evidence intake. Authorization lasts for one ownership scope."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sqlite3
from threading import get_ident
from typing import Callable, NamedTuple

from riskengine.db.application_writes import ApplicationWriteError, ApplicationWrites
from riskengine.db.evidence_encoding import (
    FINGERPRINT_VERSION, MAX_EVENTS, MAX_REQUEST_BYTES, SYNTHETIC_CONTRACT,
    canonical_request, decimal_component, fingerprint,
)
from riskengine.db.evidence_validation import _identifier, _interval, _observation_chains
from riskengine.db.lifecycle import (
    DatabaseLifecycleError, DatabaseMetadata, managed_database_path, read_database_metadata,
)
from riskengine.db.maintenance_lock import MaintenanceError, database_ownership, exists, pending_path, sidecars
from riskengine.db.private_v5 import validate_private_v5_image
from riskengine.db.schema.loader import PRIVATE_EVIDENCE_SCHEMA_VERSION


MAX_REVISION = (1 << 63) - 1
MAX_MAPPING_CANDIDATES = 512


class EvidenceIntakeError(DatabaseLifecycleError):
    def __init__(self, reason: str, detail: str | None = None):
        self.reason = reason
        super().__init__(reason if detail is None else f"{reason}: {detail}")


@dataclass(frozen=True)
class EvidenceReceipt:
    observation_id: int
    revision: int


class SyntheticIntake(NamedTuple):
    context: DatabaseMetadata
    submit: Callable[[bytes], EvidenceReceipt]
    lookup: Callable[[DatabaseMetadata, bytes], EvidenceReceipt | None]


def _identity(database):
    try:
        return ApplicationWrites._identity(database)
    except ApplicationWriteError as error:
        raise EvidenceIntakeError("stale_context", error.reason) from error


@contextmanager
def _translate_busy():
    try:
        yield
    except (sqlite3.Error, MaintenanceError) as error:
        cause = error.__cause__ if isinstance(error, MaintenanceError) else error
        if getattr(cause, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise EvidenceIntakeError("busy") from error
        raise


@contextmanager
def _connect(database, *, read_only):
    mode = "ro" if read_only else "rw"
    with closing(sqlite3.connect(database.as_uri() + f"?mode={mode}", uri=True, timeout=2)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        yield db


@contextmanager
def open_synthetic_intake(data_root: Path, *, authorize: bool = False):
    """Grant explicitly authorized, thread-bound intake for a dedicated managed root."""
    if authorize is not True or data_root is None:
        raise EvidenceIntakeError("stale_context", "explicit offline authorization required")
    database = managed_database_path(data_root)
    with _translate_busy(), database_ownership(database, exclusive=True):
        identity = _identity(database)
        owner = get_ident()
        active = True

        def check_path(*, standalone=True):
            if (not active or get_ident() != owner or _identity(database) != identity
                    or exists(pending_path(database)) or (standalone and sidecars(database))):
                raise EvidenceIntakeError("stale_context", "ownership or physical image changed")
            if standalone:
                with database.open("rb") as image:
                    header = image.read(20)
                if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
                    raise EvidenceIntakeError("stale_context", "a standalone image is required")

        def check_connection(db):
            if (db.execute("PRAGMA user_version").fetchone() != (PRIVATE_EVIDENCE_SCHEMA_VERSION,)
                    or db.execute("PRAGMA journal_mode").fetchone() != ("delete",)
                    or read_database_metadata(db) != context):
                raise EvidenceIntakeError("stale_context", "schema, identity or epoch changed")

        check_path()
        with _connect(database, read_only=True) as db:
            db.execute("BEGIN")
            if db.execute("PRAGMA user_version").fetchone() != (PRIVATE_EVIDENCE_SCHEMA_VERSION,):
                raise EvidenceIntakeError("stale_context", "a managed V5 image is required")
            validate_private_v5_image(db)
            context = read_database_metadata(db)
            check_path()

        def submit(raw):
            check_path()
            body = _decode(raw)
            if (_token(body["database_id"]), _token(body["write_epoch"])) != (
                context.database_id, context.active_write_epoch
            ):
                raise EvidenceIntakeError("stale_context", "identity or epoch changed")
            op, expected, facts, digest = _request(body, context)
            with _translate_busy(), _connect(database, read_only=False) as db, db:
                db.execute("BEGIN IMMEDIATE")
                check_path()
                check_connection(db)
                result = _submit(db, context.active_write_epoch, op, expected, facts, digest)
                check_path(standalone=False)
            return result

        def lookup(expected, operation_id):
            check_path()
            if type(expected) is not DatabaseMetadata or expected != context:
                raise EvidenceIntakeError("stale_context", "identity or epoch changed")
            if type(operation_id) is not bytes or len(operation_id) != 16 or not any(operation_id):
                raise EvidenceIntakeError("malformed_evidence", "invalid operation ID")
            with _translate_busy(), _connect(database, read_only=True) as db:
                db.execute("BEGIN")
                check_path()
                check_connection(db)
                row = _receipt(db, context.active_write_epoch, operation_id)
                check_path()
                return EvidenceReceipt(*row[:2]) if row else None

        try:
            yield SyntheticIntake(context, submit, lookup)
        finally:
            active = False


def _bounded_int(token):
    if len(token) > 19:
        raise EvidenceIntakeError("resource_limit", "integer token")
    return int(token)


def _invalid_number(_token):
    raise EvidenceIntakeError("malformed_evidence", "JSON integers only")


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise EvidenceIntakeError("malformed_evidence", "duplicate JSON field")
    return result


def _decode(raw):
    if type(raw) is not bytes:
        raise EvidenceIntakeError("malformed_evidence", "request must be UTF-8 bytes")
    if len(raw) > MAX_REQUEST_BYTES:
        raise EvidenceIntakeError("resource_limit", "raw request bytes")
    depth = 0
    quoted = escaped = False
    for byte in raw:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:  # backslash
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (91, 123):  # [ or {
            depth += 1
            if depth > 3:
                raise EvidenceIntakeError("resource_limit", "request nesting")
        elif byte in (93, 125):
            depth -= 1
            if depth < 0:
                raise EvidenceIntakeError("malformed_evidence", "unbalanced JSON")
    try:
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                          parse_int=_bounded_int, parse_float=_invalid_number, parse_constant=_invalid_number)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise EvidenceIntakeError("malformed_evidence", "invalid UTF-8 JSON") from error
    if type(body) is not dict or set(body) != {
        "database_id", "write_epoch", "operation_id", "expected_revision",
        "contract", "listing", "mapping", "observation", "events",
    }:
        raise EvidenceIntakeError("malformed_evidence", "request fields")
    return body


def _token(value):
    if type(value) is not str or not re.fullmatch(r"[0-9a-f]{32}", value) or value == "0" * 32:
        raise EvidenceIntakeError("malformed_evidence", "invalid identity, epoch or operation ID")
    return bytes.fromhex(value)


def _array(value, types):
    if (type(value) is not list or len(value) != len(types)
            or any(type(field) not in allowed for field, allowed in zip(value, types))):
        raise EvidenceIntakeError("malformed_evidence", "fact shape or scalar type")
    return tuple(value)


_TEXT = (str,)
_OPTIONAL = (str, type(None))
_INTEGER = (int,)
_FLAG = (bool,)


def _request(body, context):
    operation = _token(body["operation_id"])
    expected = body["expected_revision"]
    if type(expected) is not int or not 0 <= expected <= MAX_REVISION:
        raise EvidenceIntakeError("malformed_evidence", "expected revision")
    contract = _array(body["contract"], (_TEXT,) * 7 + (_INTEGER,))
    listing = _array(body["listing"], (_INTEGER,) + (_TEXT,) * 8)
    mapping = _array(body["mapping"], (_TEXT,) * 8 + (_FLAG,))
    observation = _array(body["observation"], (_TEXT,) * 6 + (_OPTIONAL,) * 2 + (_FLAG,) * 3)
    raw_events = body["events"]
    if type(raw_events) is not list:
        raise EvidenceIntakeError("malformed_evidence", "events must be an array")
    if len(raw_events) > MAX_EVENTS:
        raise EvidenceIntakeError("resource_limit", "event memberships")
    events = []
    try:
        for raw in raw_events:
            event = _array(raw, (_TEXT,) * 4 + (_OPTIONAL,) * 3)
            if any(token is not None and len(token) > 192 for token in event[5:]):
                raise EvidenceIntakeError("resource_limit", "decimal token")
            events.append((*event[:5], *(decimal_component(token) if token is not None else None
                                         for token in event[5:])))
        facts = dict(contract=contract, listing=listing, mapping=mapping, observation=observation, events=tuple(events))
        canonical = canonical_request(context.active_write_epoch, operation, expected, **facts)
    except EvidenceIntakeError:
        raise
    except ValueError as error:
        reason = "resource_limit" if str(error) == "evidence_request_limit" else "malformed_evidence"
        raise EvidenceIntakeError(reason, str(error)) from error
    return operation, expected, facts, fingerprint(canonical)


def _receipt(db, epoch, operation):
    return db.execute(
        "SELECT observation_id, revision, fingerprint FROM evidence_intake_receipts "
        "WHERE write_epoch=? AND operation_id=?", (epoch, operation)
    ).fetchone()


def _revision(db):
    return db.execute("SELECT coalesce(max(revision), 0) FROM evidence_intake_receipts").fetchone()[0]


def _submit(db, epoch, operation, expected, facts, digest):
    receipt = _receipt(db, epoch, operation)
    if receipt is not None:
        if receipt[2] != digest:
            raise EvidenceIntakeError("operation_conflict")
        return EvidenceReceipt(*receipt[:2])
    revision = _revision(db)
    if expected != revision:
        raise EvidenceIntakeError("stale_revision")
    if revision == MAX_REVISION:
        raise EvidenceIntakeError("revision_exhausted")
    contract = facts["contract"]
    if contract != SYNTHETIC_CONTRACT:
        _existing(db, "evidence_contract_versions",
                  "provider_key=? AND contract_key=? AND contract_version=?", contract[:3], contract)
        raise EvidenceIntakeError("malformed_evidence", "unrecognized_evidence_contract")
    try:
        chains = _validate_facts(**facts)
    except EvidenceIntakeError:
        raise
    except ValueError as error:
        reason = "resource_limit" if str(error) == "evidence_lineage_limit" else "malformed_evidence"
        raise EvidenceIntakeError(reason, str(error)) from error
    observation_id = _insert_facts(db, facts, chains)
    db.execute("INSERT INTO evidence_intake_receipts VALUES (?, ?, ?, ?, ?, ?)",
               (revision + 1, epoch, operation, FINGERPRINT_VERSION, digest, observation_id))
    return EvidenceReceipt(observation_id, revision + 1)


def _validate_facts(contract, listing, mapping, observation, events):
    instrument, security, listing_key, version, mic, currency, asset_type, start, end = listing
    provider, mapping_version, provider_listing, symbol, symbol_key, begin, through, _, _ = mapping
    for value in (security, listing_key, version, asset_type, mapping_version, provider_listing, symbol):
        _identifier(value)
    if (not 0 < instrument <= MAX_REVISION or not re.fullmatch(r"[A-Z]{4}", mic)
            or not re.fullmatch(r"[A-Z]{3}", currency) or provider != contract[0]
            or symbol_key != symbol.upper() or observation[5] != contract[3]):
        raise ValueError("invalid_evidence_identity_or_origin")
    validity = _interval(begin, through)
    if _interval(start, end).overlap(validity) != validity:
        raise ValueError("mapping_outside_historical_listing")
    closure = observation[7]
    if closure is not None and len(closure.encode("utf-8")) > 1024:
        raise EvidenceIntakeError("resource_limit", "closure reference bytes")
    for event in events:
        if event[4] is not None:
            _identifier(event[4])
    return _observation_chains(listing, mapping, observation, events)


def _insert_facts(db, facts, chains):
    contract, listing, mapping, observation = (facts[key] for key in ("contract", "listing", "mapping", "observation"))
    instrument, security, listing_key, version, mic, _, _, start, end = listing
    provider, mapping_version, provider_listing, _, alias, begin, through, _, _ = mapping
    contract_id = _existing(db, "evidence_contract_versions",
                            "provider_key=? AND contract_key=? AND contract_version=?", contract[:3], contract)
    if contract_id is None:
        contract_id = _insert(db, "evidence_contract_versions", (None, *contract))
    listing_id = _existing(db, "evidence_listing_versions",
                           "instrument_id=? AND listing_key=? AND listing_version=?",
                           (instrument, listing_key, version), listing)
    mapping_row = db.execute(
        "SELECT * FROM evidence_mapping_versions WHERE provider_key=? AND instrument_id=? AND mapping_version=?",
        (provider, instrument, mapping_version)
    ).fetchone()
    if mapping_row is not None and mapping_row[1:] != (listing_id, instrument, mic, contract_id, *mapping):
        raise EvidenceIntakeError("immutable_fact_conflict", "mapping version")
    if mapping_row is None:
        candidates = _mapping_candidates(db, provider, instrument, provider_listing, mic, alias, begin, through)
        if candidates:
            raise EvidenceIntakeError("malformed_evidence", "overlapping historical mapping")
    if listing_id is None:
        if not db.execute("SELECT 1 FROM instruments WHERE id=?", (instrument,)).fetchone():
            raise EvidenceIntakeError("malformed_evidence", "unknown instrument")
        latest = db.execute(
            "SELECT instrument_id, security_key, mic FROM evidence_listing_versions "
            "WHERE listing_key=? ORDER BY valid_from DESC LIMIT 1", (listing_key,)
        ).fetchone()
        if latest is not None and latest != (instrument, security, mic):
            raise EvidenceIntakeError("malformed_evidence", "unstable historical listing key")
        for key, value in (("listing_key", listing_key), ("instrument_id", instrument)):
            if _listing_overlap(db, key, value, start, end):
                raise EvidenceIntakeError("malformed_evidence", "overlapping historical listing")
        listing_id = _insert(db, "evidence_listing_versions", (None, *listing))
    mapping_id = (mapping_row[0] if mapping_row else
                  _insert(db, "evidence_mapping_versions", (None, listing_id, instrument, mic, contract_id, *mapping)))
    if db.execute("SELECT 1 FROM evidence_observations WHERE mapping_id=? AND observation_key=?",
                  (mapping_id, observation[0])).fetchone():
        raise EvidenceIntakeError("observation_key_conflict")
    members = _insert_events(db, mapping_id, facts["events"], chains)
    observation_id = _insert(db, "evidence_observations", (None, mapping_id, *observation))
    for key, version in members:
        _insert(db, "evidence_observation_events", (observation_id, mapping_id, key, version))
    return observation_id


def _existing(db, table, predicate, key, fact):
    row = db.execute(f"SELECT * FROM {table} WHERE {predicate}", key).fetchone()
    if row is None:
        return None
    if row[1:] != fact:
        raise EvidenceIntakeError("immutable_fact_conflict", table)
    return row[0]


def _insert(db, table, values):
    parameters = ", ".join("?" for _ in values)
    return db.execute(f"INSERT INTO {table} VALUES ({parameters})", values).lastrowid


def _insert_events(db, mapping_id, events, chains):
    facts = {(event[0], event[1]): event for event in events}
    # The validated chains are head-first. Immediate foreign keys require the
    # predecessor to be present before inserting a successor.
    for chain in chains:
        for action in reversed(chain):
            key, version, day, kind, predecessor, before, after = facts[action.key]
            values = (mapping_id, key, version, day, kind, predecessor,
                      *(before or (None, None)), *(after or (None, None)))
            existing = db.execute(
                "SELECT * FROM evidence_event_versions WHERE mapping_id=? AND event_key=? AND event_version=?",
                (mapping_id, key, version)
            ).fetchone()
            if existing is None:
                _insert(db, "evidence_event_versions", values)
            elif existing != values:
                raise EvidenceIntakeError("immutable_fact_conflict", "event version")
    return facts


def _listing_overlap(db, key, value, begin, end):
    previous = db.execute(
        f"SELECT valid_through FROM evidence_listing_versions WHERE {key}=? AND valid_from<? "
        "ORDER BY valid_from DESC LIMIT 1", (value, begin)
    ).fetchone()
    return bool((previous and previous[0] >= begin) or db.execute(
        f"SELECT 1 FROM evidence_listing_versions WHERE {key}=? AND valid_from BETWEEN ? AND ? LIMIT 1",
        (value, begin, end)
    ).fetchone())


def _mapping_candidates(db, provider, instrument, listing, mic, alias, begin, end):
    candidates = set()
    for predicate, values in (
        ("provider_key=? AND instrument_id=?", (provider, instrument)),
        ("provider_key=? AND provider_listing_key=?", (provider, listing)),
        ("provider_key=? AND mic=? AND symbol_key=?", (provider, mic, alias)),
    ):
        previous = db.execute(
            f"SELECT mapping_id, valid_through FROM evidence_mapping_versions WHERE {predicate} "
            "AND valid_from<? ORDER BY valid_from DESC LIMIT 1", (*values, begin)
        ).fetchone()
        if previous and previous[1] >= begin:
            candidates.add(previous[0])
            if len(candidates) > MAX_MAPPING_CANDIDATES:
                raise EvidenceIntakeError("resource_limit", "temporal mapping candidates")
        for mapping_id, in db.execute(
            f"SELECT mapping_id FROM evidence_mapping_versions WHERE {predicate} "
            "AND valid_from BETWEEN ? AND ? LIMIT ?", (*values, begin, end, MAX_MAPPING_CANDIDATES + 1)
        ):
            candidates.add(mapping_id)
            if len(candidates) > MAX_MAPPING_CANDIDATES:
                raise EvidenceIntakeError("resource_limit", "temporal mapping candidates")
    return candidates
