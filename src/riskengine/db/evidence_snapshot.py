"""Offline D3B4A reconstruction from an owned, validated V5 read transaction."""

from contextlib import ExitStack, contextmanager
from datetime import timezone
from pathlib import Path
import sqlite3
from threading import get_ident

from riskengine.db.action_evidence import (
    Action, ActionKind, Completeness, Evidence, IdentityState, Interval, Listing, Mapping, Origin,
)
from riskengine.db.evidence_encoding import SYNTHETIC_CONTRACT, stored_component
from riskengine.db.evidence_intake import _identity
from riskengine.db.evidence_reconciliation import (
    MAX_CANONICAL_BYTES, MAX_MAPPINGS, MAX_MEMBERS, MAX_MEMBERSHIPS, MAX_OBSERVATIONS, MAX_PROVENANCE_BYTES,
    Diagnostic, HistoricalMapping, InputError, LegacyMember, ParentIdentity, Reason,
    ReconciliationInput, SnapshotContext, _union, blocked, requirement_intervals,
)
from riskengine.db.evidence_validation import _date, _interval, _observation_facts, _timestamp
from riskengine.db.lifecycle import (
    DatabaseLifecycleError, _read_snapshot, managed_database_path, read_database_metadata,
)
from riskengine.db.maintenance_lock import database_ownership, exists, pending_path, sidecars
from riskengine.db.private_v5 import validate_private_v5_image


SQL_STEP_INTERVAL = 1000
MAX_SCOPED_SQL_STEPS = 4_000_000


@contextmanager
def open_reconciliation_snapshot(data_root: Path, *, authorize: bool = False):
    """Yield a scoped loader. The grant and transaction expire together."""
    if authorize is not True or data_root is None:
        raise InputError(Reason.INVALID_SNAPSHOT, "offline authorization")
    with ExitStack() as stack:
        try:
            database = managed_database_path(data_root)
            # Intake and managed migration already establish the ownership file.
            if not exists(database.with_name(".portfolio-access.lock")):
                raise InputError(Reason.INVALID_SNAPSHOT, "managed ownership file")
            stack.enter_context(database_ownership(database))
            identity = _identity(database)
            owner = get_ident()
            active = True

            def check_path():
                if (_identity(database) != identity or exists(pending_path(database))
                        or sidecars(database)):
                    raise InputError(Reason.INVALID_SNAPSHOT, "managed image changed")

            check_path()
            db = stack.enter_context(_read_snapshot(database))
            db.execute("PRAGMA query_only = ON")
            revision = validate_private_v5_image(db)
            metadata = read_database_metadata(db)
            context = SnapshotContext(revision, metadata.active_write_epoch)
            check_path()
        except (DatabaseLifecycleError, OSError, sqlite3.Error, TypeError) as error:
            raise InputError(Reason.INVALID_SNAPSHOT, "managed V5 validation") from error

        def load(scope, *, bridges=()):
            if not active or get_ident() != owner:
                return blocked((Diagnostic(Reason.INVALID_SNAPSHOT, ("expired snapshot grant",)),))
            try:
                check_path()
                result = _bounded_load(db, metadata.database_id, context, scope, bridges)
                check_path()
                return result
            except InputError as error:
                return blocked((error.diagnostic,), context)
            except (DatabaseLifecycleError, OSError, sqlite3.Error):
                return blocked((Diagnostic(Reason.INVALID_SNAPSHOT),), context)
            except (ValueError, TypeError, OverflowError):
                return blocked((Diagnostic(Reason.MALFORMED),), context)

        try:
            yield load
        finally:
            active = False


def _bounded_load(db, database_id, context, scope, bridges):
    steps = 0

    def check_budget():
        nonlocal steps
        steps += SQL_STEP_INTERVAL
        return steps >= MAX_SCOPED_SQL_STEPS

    db.set_progress_handler(check_budget, SQL_STEP_INTERVAL)
    try:
        return _load(db, database_id, context, scope, bridges)
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT and steps >= MAX_SCOPED_SQL_STEPS:
            raise InputError(Reason.LIMIT, "scoped SQLite work") from None
        raise
    finally:
        db.set_progress_handler(None, 0)


_MAPPING_COLUMNS = """
    m.mapping_id, m.mapping_version, m.provider_listing_key, m.symbol, m.provider_key,
    m.valid_from, m.valid_through, m.identity_state, m.listing_level,
    l.security_key, l.listing_key, l.listing_version, l.mic, l.currency,
    l.asset_type, l.valid_from, l.valid_through
"""
_MAPPING_FROM = """
    FROM main.evidence_mapping_versions AS m
    JOIN main.evidence_listing_versions AS l ON l.listing_id = m.listing_id
    WHERE m.provider_key = ? AND m.instrument_id = ?
"""


def _scoped_mappings(db, instrument, spans):
    # Validation proved that mappings cannot overlap for one provider/instrument.
    # Only the immediately preceding start can cover the left boundary.
    found = {}
    for span in spans:
        start, end = span.start.isoformat(), span.end.isoformat()
        parameters = SYNTHETIC_CONTRACT[0], instrument, start
        preceding = db.execute(
            "SELECT " + _MAPPING_COLUMNS + _MAPPING_FROM
            + " AND m.valid_from < ? ORDER BY m.valid_from DESC LIMIT 1", parameters,
        ).fetchone()
        if preceding is not None and preceding[6] >= start:
            found[preceding[0]] = preceding
        for row in db.execute(
            "SELECT " + _MAPPING_COLUMNS + _MAPPING_FROM
            + " AND m.valid_from BETWEEN ? AND ? LIMIT ?", (*parameters, end, MAX_MAPPINGS + 1),
        ):
            found[row[0]] = row
            if len(found) > MAX_MAPPINGS:
                raise InputError(Reason.LIMIT, "mappings")
        if len(found) > MAX_MAPPINGS:
            raise InputError(Reason.LIMIT, "mappings")
    for row in found.values():
        (mapping_id, version, provider_listing, symbol, provider, begin, through, state, level,
         security, listing, listing_version, mic, currency, asset, listing_begin, listing_end) = row
        identity = Listing(instrument, security, listing, mic, currency, asset)
        mapping = Mapping(identity, provider, provider_listing, symbol, version,
                          _interval(begin, through), IdentityState(state), bool(level))
        yield mapping_id, HistoricalMapping(mapping, listing_version, _interval(listing_begin, listing_end))


_OBSERVATION_SELECT = """
    SELECT observation_id FROM main.evidence_observations
    WHERE mapping_id = ? AND covered_from <= ? AND covered_through >= ?
    LIMIT ?
"""


def _assertion_observations(db, mapping_id, spans):
    """Find all observation memberships of each date-relevant logical event."""
    ranges = ", ".join("(?, ?)" for _ in spans)
    endpoints = tuple(day.isoformat() for span in spans for day in (span.start, span.end))
    return db.execute(f"""
        WITH requested(first_day, last_day) AS (VALUES {ranges}),
        relevant(event_key) AS (
            SELECT DISTINCT event_key
            FROM main.evidence_event_versions
            WHERE mapping_id = ? AND EXISTS (
                SELECT 1 FROM requested WHERE effective_date BETWEEN first_day AND last_day
            )
        )
        SELECT DISTINCT j.observation_id
        FROM relevant
        CROSS JOIN main.evidence_observation_events AS j
        WHERE j.mapping_id = ? AND j.event_key = relevant.event_key
        LIMIT ?
    """, (*endpoints, mapping_id, mapping_id, MAX_OBSERVATIONS + 1))


def _scoped_observations(db, mappings, spans):
    count = memberships = 0
    for mapping_id, historical in mappings:
        mapping = historical.mapping
        found = set()
        overlaps = tuple(overlap for span in spans if (overlap := mapping.valid.overlap(span)))
        for overlap in overlaps:
            found.update(row[0] for row in db.execute(_OBSERVATION_SELECT, (
                mapping_id, overlap.end.isoformat(), overlap.start.isoformat(), MAX_OBSERVATIONS + 1,
            )))
            if count + len(found) > MAX_OBSERVATIONS:
                raise InputError(Reason.LIMIT, "observations")
        for observation_id, in _assertion_observations(db, mapping_id, overlaps):
            found.add(observation_id)
            if count + len(found) > MAX_OBSERVATIONS:
                raise InputError(Reason.LIMIT, "observations")
        count += len(found)
        for observation_id in sorted(found):
            facts = _observation_facts(db, observation_id)
            memberships += len(facts["events"])
            if memberships > MAX_MEMBERSHIPS:
                raise InputError(Reason.LIMIT, "event memberships")
            key, begin, end, retrieved, complete, origin, final, marker, conflict, superseded, unresolved = facts["observation"]
            events = tuple(
                Action(event, version, _date(day), ActionKind(kind),
                       stored_component(*before) if before else None, stored_component(*after) if after else None,
                       (event, predecessor) if predecessor else None)
                for event, version, day, kind, predecessor, before, after in facts["events"]
            )
            yield Evidence(key, mapping, SYNTHETIC_CONTRACT[1], _interval(begin, end),
                           _timestamp(retrieved).astimezone(timezone.utc), _date(final) if final else None,
                           Completeness(complete), Origin(origin), marker, events, conflict, superseded, unresolved)


def _members(db, projection):
    if projection is None:
        return ()
    # Bound each field before transferring it into Python. Keep the same
    # provenance strings and bit order as the accepted V4 projection.
    rows = db.execute("""
        SELECT original_action_id, ex_date, ratio_bits,
               CASE WHEN length(CAST(source AS BLOB)) <= ? THEN source END,
               CASE WHEN length(CAST(fetched_at AS BLOB)) <= ? THEN fetched_at END
        FROM main.corporate_action_legacy_members WHERE projection_id = ?
        ORDER BY ex_date, action_type LIMIT ?
    """, (2 * MAX_PROVENANCE_BYTES, 2 * MAX_PROVENANCE_BYTES, projection, MAX_MEMBERS + 1))
    members = []
    text_length = 0
    for original_id, day, bits, source, fetched_at in rows:
        if source is None or fetched_at is None or len(members) == MAX_MEMBERS:
            raise InputError(Reason.LIMIT, "accepted members")
        source_bytes, timestamp_bytes = len(source.encode("utf-8")), len(fetched_at.encode("utf-8"))
        if max(source_bytes, timestamp_bytes) > MAX_PROVENANCE_BYTES:
            raise InputError(Reason.LIMIT, "accepted member provenance")
        text_length += source_bytes + timestamp_bytes
        if text_length > MAX_CANONICAL_BYTES:
            raise InputError(Reason.LIMIT, "accepted member provenance")
        members.append(LegacyMember(original_id, _date(day), bits, source, fetched_at))
    return tuple(members)


def _load(db, database_id, context, scope, bridges):
    if not db.in_transaction:
        raise InputError(Reason.INVALID_SNAPSHOT, "snapshot transaction")
    required = requirement_intervals(scope)
    if type(bridges) is not tuple:
        raise InputError(Reason.MALFORMED, "bridges")
    if len(bridges) > MAX_MEMBERS:
        raise InputError(Reason.LIMIT, "bridges")
    instrument = scope.listing.instrument
    if db.execute("SELECT 1 FROM main.instruments WHERE id = ?", (instrument,)).fetchone() is None:
        raise InputError(Reason.IDENTITY, "instrument")
    head = db.execute("""
        SELECT projection_id FROM main.corporate_action_projection_heads WHERE instrument_id = ?
    """, (instrument,)).fetchone()
    parent = ParentIdentity(database_id, instrument, head[0] if head else None)
    members = _members(db, parent.projection_id)
    spans = _union((*required, *(Interval(day, day) for day in scope.acquisition_days)))
    mappings = tuple(_scoped_mappings(db, instrument, spans))
    observations = tuple(_scoped_observations(db, mappings, spans))
    return ReconciliationInput(scope, parent, members, tuple(mapping for _, mapping in mappings),
                               observations, context, bridges)
