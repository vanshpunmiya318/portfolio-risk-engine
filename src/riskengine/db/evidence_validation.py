"""Semantic checks for private evidence images. This module has no writer."""

from datetime import date, datetime
import re

from riskengine.db.action_evidence import (
    Action, ActionKind, Completeness, Evidence, IdentityState, Interval, Listing, Mapping, Origin, event_chains,
)
from riskengine.db.evidence_encoding import (
    CLOSURE_REFERENCE, FINGERPRINT_VERSION, MAX_EVENTS, MAX_LINEAGE, SYNTHETIC_CONTRACT,
    canonical_request, fingerprint, stored_component,
)


def _identifier(value):
    if not re.fullmatch(r"[!-~](?:[ -~]{0,126}[!-~])?", value, re.ASCII):
        raise ValueError("noncanonical_evidence_identifier")


def _date(value):
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError("invalid_evidence_calendar_date") from None
    if parsed.isoformat() != value:
        raise ValueError("noncanonical_evidence_date")
    return parsed


def _interval(start, end):
    return Interval(_date(start), _date(end))


def _timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("invalid_evidence_timestamp") from None
    if parsed.isoformat(timespec="microseconds").replace("+00:00", "Z") != value:
        raise ValueError("noncanonical_evidence_timestamp")
    return parsed


def _require_no_overlap(rows, key_size):
    """Scan a key/start-ordered stream. Endpoints are inclusive."""
    previous_key = None
    previous_end = None
    for row in rows:
        key, start, end = row[:key_size], row[-2], row[-1]
        _interval(start, end)
        if key == previous_key and start <= previous_end:
            raise ValueError("overlapping_historical_identity")
        previous_key, previous_end = key, end


def _validate_identity(connection):
    for row in connection.execute("SELECT * FROM evidence_contract_versions"):
        if row[1:] != SYNTHETIC_CONTRACT:
            raise ValueError("unrecognized_evidence_contract")
    for key, size in (
        ("instrument_id", 1), ("listing_key", 1),
    ):
        _require_no_overlap(connection.execute(
            f"SELECT {key}, valid_from, valid_through FROM evidence_listing_versions ORDER BY {key}, valid_from"
        ), size)
    previous_key = None
    previous_identity = None
    for key, instrument, security, version, mic, currency, asset_type in connection.execute("""
        SELECT listing_key, instrument_id, security_key, listing_version, mic, currency, asset_type
        FROM evidence_listing_versions ORDER BY listing_key, valid_from
    """):
        for value in (key, security, version, asset_type):
            _identifier(value)
        if len(mic.encode("utf-8")) != 4 or not re.fullmatch(r"[A-Z]{4}", mic):
            raise ValueError("noncanonical_evidence_mic")
        if len(currency.encode("utf-8")) != 3 or not re.fullmatch(r"[A-Z]{3}", currency):
            raise ValueError("noncanonical_evidence_currency")
        identity = (instrument, security, mic)
        if key == previous_key and identity != previous_identity:
            raise ValueError("unstable_historical_listing_key")
        previous_key, previous_identity = key, identity
    for provider, contract_provider, version, key, symbol, begin, end, listing_begin, listing_end in connection.execute("""
        SELECT m.provider_key, c.provider_key, m.mapping_version, m.provider_listing_key,
               m.symbol, m.valid_from, m.valid_through, l.valid_from, l.valid_through
        FROM evidence_mapping_versions AS m
        JOIN evidence_contract_versions AS c USING (contract_id)
        JOIN evidence_listing_versions AS l USING (listing_id)
    """):
        for value in (version, key, symbol):
            _identifier(value)
        if provider != contract_provider:
            raise ValueError("mapping_contract_provider_mismatch")
        if not listing_begin <= begin <= end <= listing_end:
            raise ValueError("mapping_outside_historical_listing")
    for keys, size in (
        ("provider_key, instrument_id", 2), ("provider_key, provider_listing_key", 2),
        ("provider_key, mic, symbol_key", 3),
    ):
        _require_no_overlap(connection.execute(
            f"SELECT {keys}, valid_from, valid_through FROM evidence_mapping_versions ORDER BY {keys}, valid_from"
        ), size)


# These EXCEPT queries check both the reverse receipt relationship and
# reachability. SQLite reads each input once and uses a temporary set.
_REFERENCES = (
    ("contract_id FROM evidence_contract_versions", "contract_id FROM evidence_mapping_versions"),
    ("listing_id FROM evidence_listing_versions", "listing_id FROM evidence_mapping_versions"),
    ("mapping_id FROM evidence_mapping_versions", "mapping_id FROM evidence_observations"),
    ("mapping_id, event_key, event_version FROM evidence_event_versions",
     "mapping_id, event_key, event_version FROM evidence_observation_events"),
    ("observation_id FROM evidence_observations", "observation_id FROM evidence_intake_receipts"),
)


def _observation_facts(connection, observation_id):
    row = connection.execute("""
        SELECT l.instrument_id, l.security_key, l.listing_key, l.listing_version,
               l.mic, l.currency, l.asset_type, l.valid_from, l.valid_through,
               m.provider_key, m.mapping_version, m.provider_listing_key, m.symbol, m.symbol_key,
               m.valid_from, m.valid_through, m.identity_state, m.listing_level,
               o.observation_key, o.covered_from, o.covered_through, o.retrieved_at_utc, o.completeness,
               o.origin, o.final_through, o.closure_reference, o.conflict, o.superseded, o.reconciliation
        FROM evidence_observations AS o
        JOIN evidence_mapping_versions AS m USING (mapping_id)
        JOIN evidence_listing_versions AS l USING (listing_id)
        WHERE o.observation_id = ?
    """, (observation_id,)).fetchone()
    if row is None:
        raise ValueError("missing_evidence_observation")
    listing, mapping, observation = row[:9], row[9:18], row[18:]
    mapping = (*mapping[:-1], bool(mapping[-1]))
    observation = (*observation[:8], *map(bool, observation[8:]))
    event_rows = connection.execute("""
        SELECT e.event_key, e.event_version, e.effective_date, e.kind, e.replaces_version,
               e.before_coefficient, e.before_exponent, e.after_coefficient, e.after_exponent
        FROM evidence_observation_events AS j
        JOIN evidence_event_versions AS e USING (mapping_id, event_key, event_version)
        WHERE j.observation_id = ?
        ORDER BY j.event_key, j.event_version
        LIMIT ?
    """, (observation_id, MAX_EVENTS + 1)).fetchall()
    if len(event_rows) > MAX_EVENTS:
        raise ValueError("evidence_event_limit")
    events = tuple((*row[:5], row[5:7] if row[5] is not None else None,
                    row[7:9] if row[7] is not None else None) for row in event_rows)
    _observation_chains(listing, mapping, observation, events)
    return dict(contract=SYNTHETIC_CONTRACT, listing=listing, mapping=mapping,
                observation=observation, events=events)


def _observation_chains(listing, mapping, observation, events):
    """Apply the accepted per-observation semantics to stored or incoming facts."""
    _identifier(observation[0])
    historical_listing = Listing(listing[0], listing[1], listing[2], *listing[4:7])
    mapping_valid = _interval(*mapping[5:7])
    historical_mapping = Mapping(historical_listing, mapping[0], mapping[2], mapping[3],
                                 mapping[1], mapping_valid, IdentityState(mapping[7]), bool(mapping[8]))
    closure = observation[7]
    if closure is not None and closure != CLOSURE_REFERENCE:
        raise ValueError("unrecognized_fixture_closure")
    actions = []
    for key, version, day_text, kind, replaces, before_pair, after_pair in events:
        _identifier(key)
        _identifier(version)
        day = _date(day_text)
        if not mapping_valid.start <= day <= mapping_valid.end:
            raise ValueError("event_outside_historical_mapping")
        actions.append(Action(key, version, day, ActionKind(kind),
                              stored_component(*before_pair) if before_pair is not None else None,
                              stored_component(*after_pair) if after_pair is not None else None,
                              (key, replaces) if replaces is not None else None))
    evidence = Evidence(observation[0], historical_mapping, SYNTHETIC_CONTRACT[1],
                        _interval(*observation[1:3]), _timestamp(observation[3]),
                        _date(observation[6]) if observation[6] is not None else None,
                        Completeness(observation[4]), Origin(observation[5]), closure, tuple(actions),
                        *observation[8:])
    chains = event_chains(evidence.scoped_events())
    if any(len(chain) > MAX_LINEAGE for chain in chains):
        raise ValueError("evidence_lineage_limit")
    return chains


def validate_evidence(connection, active_epoch: bytes) -> int:
    """Return the validated receipt-derived revision for a caller-held snapshot."""
    _validate_identity(connection)
    for fact, reference in _REFERENCES:
        if connection.execute(f"SELECT {fact} EXCEPT SELECT {reference} LIMIT 1").fetchone() is not None:
            raise ValueError("orphan_evidence_fact_or_missing_receipt")
    revision = 0
    previous_epoch = None
    seen_epochs = set()
    for sequence, epoch, operation, version, digest, observation_id in connection.execute(
        "SELECT * FROM evidence_intake_receipts ORDER BY revision"
    ):
        if sequence != revision + 1:
            raise ValueError("noncontiguous_evidence_revision")
        if version != FINGERPRINT_VERSION:
            raise ValueError("unsupported_evidence_fingerprint_version")
        if epoch != previous_epoch:
            if epoch in seen_epochs or previous_epoch == active_epoch:
                raise ValueError("reopened_evidence_epoch")
            seen_epochs.add(epoch)
            previous_epoch = epoch
        request = canonical_request(epoch, operation, revision, **_observation_facts(connection, observation_id))
        if fingerprint(request) != digest:
            raise ValueError("evidence_fingerprint_mismatch")
        revision = sequence
    return revision
