"""Pure, unassessed projection proposals from explicitly scoped V5 facts."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from hashlib import sha256
import json
from math import isfinite
import re
from struct import pack, unpack

from riskengine.db.action_evidence import (
    Action, ActionKind, Completeness, EventScope, Evidence, IdentityState, Interval,
    Listing, Mapping, Origin, event_chains, exposure_after,
)
from riskengine.db.evidence_encoding import CLOSURE_REFERENCE, MAX_EVENTS, MAX_LINEAGE, SYNTHETIC_CONTRACT


MAX_REQUIREMENTS = 128
MAX_MAPPINGS = 128
MAX_OBSERVATIONS = 1024
MAX_MEMBERSHIPS = 8192
MAX_MEMBERS = 2048
MAX_CANONICAL_BYTES = 4 * 1024 * 1024
MAX_PROVENANCE_BYTES = 32 * 1024
POLICY_VERSION = 1
_IDENTIFIER = re.compile(r"[!-~](?:[ -~]{0,126}[!-~])?", re.ASCII)


@dataclass(frozen=True, order=True)
class CoverageRequirement:
    anchor: date
    cutoff: date


@dataclass(frozen=True, order=True)
class EventReference:
    mapping: str
    event: str
    version: str


@dataclass(frozen=True)
class HistoricalMapping:
    mapping: Mapping
    listing_version: str
    listing_validity: Interval


@dataclass(frozen=True)
class ParentIdentity:
    database_id: bytes
    instrument: int
    projection_id: int | None


@dataclass(frozen=True)
class LegacyMember:
    original_id: int
    day: date
    ratio_bits: bytes
    source: str
    fetched_at: str


@dataclass(frozen=True)
class SyntheticMember:
    action: Action


class Intent(StrEnum):
    REPLACE = "replace"
    CANCEL = "cancel"
    ADD = "add"


@dataclass(frozen=True)
class LegacyBridge:
    parent: ParentIdentity
    member_id: int
    day: date
    action_kind: ActionKind
    ratio_bits: bytes
    historical_mapping: HistoricalMapping
    event: EventReference
    predecessors: tuple[EventReference, ...]
    intent: Intent
    policy_version: int = 1


@dataclass(frozen=True)
class Scope:
    listing: Listing
    coverage: tuple[CoverageRequirement, ...]
    acquisition_days: tuple[date, ...]
    clock: datetime
    policy_version: int = POLICY_VERSION
    contract: tuple = SYNTHETIC_CONTRACT


@dataclass(frozen=True)
class SnapshotContext:
    revision: int
    write_epoch: bytes


@dataclass(frozen=True)
class ReconciliationInput:
    scope: Scope
    parent: ParentIdentity
    parent_members: tuple[LegacyMember | SyntheticMember, ...]
    mappings: tuple[HistoricalMapping, ...]
    observations: tuple[Evidence, ...]
    snapshot: SnapshotContext
    bridges: tuple[LegacyBridge, ...] = ()


class Reason(StrEnum):
    INVALID_SNAPSHOT = "invalid_snapshot_context"
    MALFORMED = "malformed_input"
    LIMIT = "resource_limit"
    IDENTITY = "identity_unverified"
    CONTINUITY = "identity_continuity_unverified"
    GAP = "coverage_gap"
    CONTRACT = "unsupported_contract"
    STALE = "stale_evidence"
    INCOMPLETE = "incomplete_evidence"
    CLOSURE = "closure_missing"
    PROVISIONAL = "provisional_evidence"
    CONFLICT = "observation_conflict"
    RECONCILIATION = "reconciliation_required"
    PREDECESSOR = "unresolved_predecessor"
    BRANCH = "competing_lineage"
    IMMUTABLE = "immutable_fact_conflict"
    UNSUPPORTED = "unsupported_action"
    SLOT = "ambiguous_same_day_actions"
    BRIDGE = "missing_or_invalid_legacy_bridge"


@dataclass(frozen=True)
class Diagnostic:
    reason: Reason
    references: tuple[str, ...] = ()
    interval: Interval | None = None


@dataclass(frozen=True)
class QualifiedCoverage:
    mapping: str
    observation: str
    intervals: tuple[Interval, ...]


@dataclass(frozen=True)
class Change:
    intent: Intent
    prior: LegacyMember | SyntheticMember | None
    lineage: tuple[Action, ...]
    bridge: LegacyBridge | None = None


@dataclass(frozen=True)
class Candidate:
    parent: ParentIdentity
    scope: Scope
    mappings: tuple[HistoricalMapping, ...]
    observations: tuple[Evidence, ...]
    qualified: tuple[QualifiedCoverage, ...]
    members: tuple[LegacyMember | SyntheticMember, ...]
    changes: tuple[Change, ...]

    @property
    def unchanged(self) -> bool:
        return not self.changes

    @property
    def materialized_slots(self) -> tuple[tuple[date, bytes], ...]:
        return tuple((_day(member), member.ratio_bits if isinstance(member, LegacyMember)
                      else pack(">d", member.action.multiplier())) for member in self.members)


class Outcome(StrEnum):
    RECONCILED_UNASSESSED = "reconciled_unassessed"
    NO_ELIGIBLE_CANDIDATE = "no_eligible_candidate"


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    diagnostics: tuple[Diagnostic, ...]
    snapshot: SnapshotContext | None = None
    candidate: Candidate | None = None
    semantic_fingerprint: str | None = None


class InputError(ValueError):
    def __init__(self, reason: Reason, *references: str):
        self.diagnostic = Diagnostic(reason, references)
        super().__init__(reason)


def _day(member):
    return member.day if isinstance(member, LegacyMember) else member.action.day


def _event(action):
    return EventReference(action.scope.mapping_version, action.event, action.version)


def _mapping_key(mapping):
    return mapping.provider, mapping.listing.instrument, mapping.version


def _listing_identity(listing):
    return listing.instrument, listing.security, listing.mic


def _logical_event(action):
    scope = action.scope
    return scope.provider, scope.listing.instrument, scope.mapping_version, action.event


def _ids(*values):
    return all(type(value) is str and _IDENTIFIER.fullmatch(value) for value in values)


def requirement_intervals(scope: Scope) -> tuple[Interval, ...]:
    """Normalize supplied exposure ranges while preserving their declarations in Scope."""
    if (type(scope) is not Scope or type(scope.coverage) is not tuple
            or type(scope.acquisition_days) is not tuple):
        raise InputError(Reason.MALFORMED, "scope")
    if max(len(scope.coverage), len(scope.acquisition_days)) > MAX_REQUIREMENTS:
        raise InputError(Reason.LIMIT, "requirements")
    if (any(type(item) is not CoverageRequirement or type(item.anchor) is not date
            or type(item.cutoff) is not date for item in scope.coverage)
            or any(type(day) is not date for day in scope.acquisition_days)
            or len(set(scope.coverage)) != len(scope.coverage)
            or len(set(scope.acquisition_days)) != len(scope.acquisition_days)
            or type(scope.listing) is not Listing or not _ids(
                scope.listing.listing, scope.listing.security, scope.listing.asset_type,
                scope.listing.mic, scope.listing.currency,
            ) or scope.listing.instrument >= 2**63
            or type(scope.policy_version) is not int or scope.policy_version != POLICY_VERSION
            or type(scope.clock) is not datetime or scope.clock.tzinfo is not timezone.utc):
        raise InputError(Reason.MALFORMED, "scope")
    if (type(scope.contract) is not tuple or scope.contract != SYNTHETIC_CONTRACT
            or any(type(value) is not str for value in scope.contract[:-1])
            or type(scope.contract[-1]) is not int):
        raise InputError(Reason.CONTRACT)
    return _union(tuple(span for item in scope.coverage
                        if (span := exposure_after(item.anchor, item.cutoff)) is not None))


def _union(spans):
    merged = []
    for span in sorted(spans):
        if merged and span.start.toordinal() <= merged[-1].end.toordinal() + 1:
            previous = merged[-1]
            merged[-1] = Interval(previous.start, max(previous.end, span.end))
        else:
            merged.append(span)
    return tuple(merged)


def _gaps(required, coverage):
    for requirement in required:
        cursor = requirement.start.toordinal()
        for span in coverage:
            shared = requirement.overlap(span)
            if shared is None:
                continue
            if cursor < shared.start.toordinal():
                yield Interval(date.fromordinal(cursor), date.fromordinal(shared.start.toordinal() - 1))
            cursor = max(cursor, shared.end.toordinal() + 1)
        if cursor <= requirement.end.toordinal():
            yield Interval(date.fromordinal(cursor), requirement.end)


def _bounds(source):
    for values, limit, name in (
        (source.mappings, MAX_MAPPINGS, "mappings"),
        (source.observations, MAX_OBSERVATIONS, "observations"),
        (source.parent_members, MAX_MEMBERS, "accepted members"),
        (source.bridges, MAX_MEMBERS, "bridges"),
    ):
        if type(values) is not tuple:
            raise InputError(Reason.MALFORMED, name)
        if len(values) > limit:
            raise InputError(Reason.LIMIT, name)
    if any(type(e) is not Evidence for e in source.observations):
        raise InputError(Reason.MALFORMED, "observations")
    if (any(len(e.events) > MAX_EVENTS for e in source.observations)
            or sum(len(e.events) for e in source.observations) > MAX_MEMBERSHIPS):
        raise InputError(Reason.LIMIT, "event memberships")
    if any(type(b) is not LegacyBridge or type(b.predecessors) is not tuple for b in source.bridges):
        raise InputError(Reason.MALFORMED, "bridges")
    if any(len(b.predecessors) >= MAX_LINEAGE for b in source.bridges):
        raise InputError(Reason.LIMIT, "bridge lineage")


def _identity(source, required, diagnostics):
    scope = source.scope
    identity_spans = _union((*required, *(Interval(d, d) for d in scope.acquisition_days)))
    if not scope.listing.supported:
        diagnostics.append(Diagnostic(Reason.IDENTITY, (scope.listing.listing,)))
    eligible = {}
    versions = {}
    listings = {}
    listing_identities = {}
    for item in source.mappings:
        if (type(item) is not HistoricalMapping or type(item.mapping) is not Mapping
                or type(item.listing_validity) is not Interval
                or not _ids(item.listing_version, item.mapping.version, item.mapping.symbol,
                            item.mapping.provider, item.mapping.provider_listing)):
            raise InputError(Reason.MALFORMED, "mapping")
        mapping = item.mapping
        listing = mapping.listing
        mapping_key = _mapping_key(mapping)
        if versions.setdefault(mapping_key, item) != item:
            diagnostics.append(Diagnostic(Reason.IMMUTABLE, ("mapping", mapping.version)))
        listing_key = listing.instrument, listing.listing, item.listing_version
        listing_fact = listing, item.listing_validity
        if listings.setdefault(listing_key, listing_fact) != listing_fact:
            diagnostics.append(Diagnostic(Reason.IMMUTABLE, ("listing", listing.listing, item.listing_version)))
        identity = _listing_identity(listing)
        if listing_identities.setdefault(listing.listing, identity) != identity:
            diagnostics.append(Diagnostic(Reason.IDENTITY, ("unstable historical listing", listing.listing)))
        if listing != scope.listing and any(mapping.valid.overlap(span) for span in identity_spans):
            diagnostics.append(Diagnostic(Reason.IDENTITY, (mapping.version,), mapping.valid))
    if any(item.reason is Reason.IMMUTABLE for item in diagnostics):
        return eligible
    # V5 listing versions cannot overlap for one instrument or listing key.
    for key_index in (0, 1):
        by_identity = {}
        for key, (_, validity) in listings.items():
            by_identity.setdefault(key[key_index], []).append(validity)
        ordered_spans = (sorted(intervals) for intervals in by_identity.values())
        if any(left.overlap(right) for intervals in ordered_spans
               for left, right in zip(intervals, intervals[1:])):
            diagnostics.append(Diagnostic(Reason.IDENTITY, ("overlapping historical listing",)))
    for item in sorted(versions.values(), key=lambda item: item.mapping.version):
        mapping = item.mapping
        version = mapping.version
        if not any(mapping.valid.overlap(span) for span in identity_spans):
            continue
        if (mapping.listing != scope.listing or mapping.provider != SYNTHETIC_CONTRACT[0]
                or mapping.state is not IdentityState.VERIFIED or not mapping.listing_level
                or item.listing_validity.overlap(mapping.valid) != mapping.valid):
            diagnostics.append(Diagnostic(Reason.IDENTITY, (version,), mapping.valid))
            continue
        eligible[version] = item
    ordered = sorted(eligible.values(), key=lambda item: (item.mapping.valid, item.mapping.version))
    for first, second in zip(ordered, ordered[1:]):
        left, right = first.mapping, second.mapping
        shared = left.valid.overlap(right.valid)
        if shared:
            diagnostics.append(Diagnostic(Reason.IDENTITY, (left.version, right.version), shared))
    for missing in _gaps(identity_spans, _union(tuple(item.mapping.valid for item in ordered))):
        diagnostics.append(Diagnostic(Reason.IDENTITY, (), missing))
    # Each supplied interval must maintain provider-listing continuity. Distinct
    # requirements may refer to disconnected periods of the same historical listing.
    for span in identity_spans:
        relevant = [item.mapping for item in ordered if item.mapping.valid.overlap(span)]
        if len({mapping.provider_listing for mapping in relevant}) > 1:
            diagnostics.append(Diagnostic(Reason.CONTINUITY, tuple(m.version for m in relevant), span))
    return eligible


def _qualification(observation, clock):
    if observation.conflict:
        return Reason.CONFLICT
    if observation.reconciliation:
        return Reason.RECONCILIATION
    if (observation.observed > clock
            or clock - observation.observed > timedelta(seconds=SYNTHETIC_CONTRACT[-1])):
        return Reason.STALE
    if observation.completeness not in (Completeness.EVENT_FREE, Completeness.WITH_EVENTS):
        return Reason.INCOMPLETE
    if observation.closure != CLOSURE_REFERENCE:
        return Reason.CLOSURE
    return None


def _immutable_observations(source, diagnostics):
    """Validate the bounded supplied bundle before selecting candidate observations."""
    mappings = {_mapping_key(item.mapping): item.mapping for item in source.mappings}
    bindings = {key: (mapping.listing, mapping.provider_listing) for key, mapping in mappings.items()}
    contracts = {key: SYNTHETIC_CONTRACT[1] for key in mappings if key[0] == SYNTHETIC_CONTRACT[0]}
    listings = {item.mapping.listing.listing: _listing_identity(item.mapping.listing) for item in source.mappings}
    observations = {}
    events = {}

    def record_binding(key, listing, provider_listing, contract):
        binding = listing, provider_listing
        expected_binding = bindings.setdefault(key, binding)
        expected_contract = contracts.setdefault(key, contract)
        if expected_binding != binding or expected_contract != contract:
            diagnostics.append(Diagnostic(Reason.IMMUTABLE, ("mapping", key[2])))
        listing_key = listing.listing
        identity = _listing_identity(listing)
        if listings.setdefault(listing_key, identity) != identity:
            diagnostics.append(Diagnostic(Reason.IDENTITY, ("unstable historical listing", listing_key)))

    def record_event(action):
        key = (*_logical_event(action), action.version)
        if events.setdefault(key, action) != action:
            ref = _event(action)
            diagnostics.append(Diagnostic(Reason.IMMUTABLE, ("event", ref.mapping, ref.event, ref.version)))

    for member in source.parent_members:
        if (type(member) is SyntheticMember and type(member.action) is Action
                and member.action.scope is not None):
            scope = member.action.scope
            key = scope.provider, scope.listing.instrument, scope.mapping_version
            record_binding(key, scope.listing, scope.provider_listing, scope.contract)
            record_event(member.action)
    for observation in source.observations:
        mapping = observation.mapping
        mapping_key = _mapping_key(mapping)
        reference = mapping.version, observation.observation
        if mappings.setdefault(mapping_key, mapping) != mapping:
            diagnostics.append(Diagnostic(Reason.IMMUTABLE, ("mapping", mapping.version)))
        record_binding(mapping_key, mapping.listing, mapping.provider_listing, observation.contract)
        malformed = set()
        if (not _ids(*reference) or observation.observed.tzinfo is not timezone.utc
                or observation.closure is not None and not _ids(observation.closure)):
            malformed.add("observation")
        scope = EventScope.from_mapping(mapping, observation.contract)
        members = {}
        for event in observation.events:
            if not _ids(event.event, event.version, *(event.replaces or ())):
                malformed.add("event identifier")
                continue
            if not mapping.valid.start <= event.day <= mapping.valid.end:
                malformed.add("event membership")
                continue
            try:
                action = event.bind(scope)
            except ValueError:
                malformed.add("event scope")
                continue
            record_event(action)
            if action.key in members:
                malformed.add("event membership")
            members[action.key] = action
        if malformed:
            diagnostics.extend(Diagnostic(Reason.MALFORMED, (label, *reference)) for label in sorted(malformed))
            continue
        normalized = replace(observation, events=tuple(members[key] for key in sorted(members)))
        if observations.setdefault((*mapping_key, observation.observation), normalized) != normalized:
            diagnostics.append(Diagnostic(Reason.IMMUTABLE, ("observation", *reference)))
    return tuple(observations[key] for key in sorted(observations))


def _observations(source, supplied, required, eligible, diagnostics):
    qualified = []
    observations = []
    assertions = {}
    acquisitions = set(source.scope.acquisition_days)
    required_starts = tuple(span.start for span in required)

    def in_exposure(day):
        index = bisect_right(required_starts, day) - 1
        return index >= 0 and day <= required[index].end

    required_keys = set()
    acquisition_keys = set()
    for observation in supplied:
        for event in observation.events:
            key = _logical_event(event)
            if in_exposure(event.day):
                required_keys.add(key)
            if event.day in acquisitions:
                acquisition_keys.add(key)
    for member in source.parent_members:
        if type(member) is SyntheticMember and type(member.action) is Action and member.action.scope is not None:
            action = member.action
            namespace = _logical_event(action)
            if in_exposure(action.day):
                required_keys.add(namespace)
            if action.day in acquisitions:
                acquisition_keys.add(namespace)
    relevant_keys = required_keys | acquisition_keys
    for observation in supplied:
        reference = observation.mapping.version, observation.observation
        spans = tuple(shared for span in required if (shared := span.overlap(observation.covered)))
        days = tuple(day for day in source.scope.acquisition_days
                     if observation.covered.start <= day <= observation.covered.end)
        if not spans and not days and not any(_logical_event(event) in relevant_keys for event in observation.events):
            continue
        historical = eligible.get(reference[0])
        if historical is None or historical.mapping != observation.mapping:
            diagnostics.append(Diagnostic(Reason.IDENTITY, reference, observation.covered))
            continue
        if observation.contract != SYNTHETIC_CONTRACT[1] or observation.origin is not Origin.SYNTHETIC:
            diagnostics.append(Diagnostic(Reason.CONTRACT, reference, observation.covered))
            continue
        events = observation.events
        keys = {action.key for action in events}
        observations.append(observation)
        if any(action.replaces and action.replaces not in keys for action in events):
            if observation.superseded:
                diagnostics.append(Diagnostic(Reason.MALFORMED, ("superseded event membership", *reference)))
            else:
                diagnostics.append(Diagnostic(Reason.PREDECESSOR, reference, observation.covered))
            continue
        try:
            chains = event_chains(events)
        except ValueError:
            if observation.superseded:
                diagnostics.append(Diagnostic(Reason.MALFORMED, ("superseded event lineage", *reference)))
            else:
                diagnostics.append(Diagnostic(Reason.BRANCH, reference, observation.covered))
            continue
        if any(len(chain) > MAX_LINEAGE for chain in chains):
            raise InputError(Reason.LIMIT, "lineage", *reference)
        if observation.superseded:
            continue
        heads = tuple(chain[0] for chain in chains if chain[0].kind is not ActionKind.CANCELLATION)
        heads_in_window = tuple(head for head in heads if observation.covered.start <= head.day <= observation.covered.end)
        if (observation.completeness in (Completeness.EVENT_FREE, Completeness.WITH_EVENTS)
                and bool(heads_in_window) != (observation.completeness is Completeness.WITH_EVENTS)):
            diagnostics.append(Diagnostic(Reason.CONFLICT, reference, observation.covered))
        if days and (observation.conflict or observation.reconciliation):
            reason = Reason.CONFLICT if observation.conflict else Reason.RECONCILIATION
            diagnostics.extend(Diagnostic(reason, reference, Interval(day, day)) for day in days)
        qualified_spans = []
        qualification_issue = _qualification(observation, source.scope.clock)
        for span in spans:
            if qualification_issue is not None:
                diagnostics.append(Diagnostic(qualification_issue, reference, span))
                continue
            final = observation.final_through
            if final is None or final < span.start:
                diagnostics.append(Diagnostic(Reason.PROVISIONAL, reference, span))
                continue
            if final < span.end:
                diagnostics.append(Diagnostic(
                    Reason.PROVISIONAL, reference, Interval(final + timedelta(days=1), span.end)
                ))
            qualified_spans.append(Interval(span.start, min(span.end, final)))
        acquisition_heads = [head.day for head in heads if head.day in days]
        if len(acquisition_heads) != len(set(acquisition_heads)):
            diagnostics.append(Diagnostic(Reason.SLOT, reference))
        for chain in chains:
            head = chain[0]
            namespace = _logical_event(head)
            if namespace not in relevant_keys:
                continue
            event_reference = (*reference, head.event, head.version)
            if head.kind is ActionKind.UNSUPPORTED:
                diagnostics.append(Diagnostic(Reason.UNSUPPORTED, event_reference))
            if namespace not in required_keys:
                if observation.conflict or observation.reconciliation:
                    reason = Reason.CONFLICT if observation.conflict else Reason.RECONCILIATION
                    diagnostics.append(Diagnostic(reason, event_reference))
                continue
            if qualification_issue is not None:
                diagnostics.append(Diagnostic(qualification_issue, event_reference))
                continue
            if observation.final_through is None or observation.final_through < head.day:
                diagnostics.append(Diagnostic(Reason.PROVISIONAL, event_reference, Interval(head.day, head.day)))
                continue
            # Event authority does not contribute a day of positive coverage.
            assertions.setdefault((reference[0], head.event), []).append((chain, reference))
        if qualified_spans:
            qualified.append(QualifiedCoverage(*reference, tuple(qualified_spans)))
    return tuple(observations), tuple(qualified), assertions


def _lineages(assertions, diagnostics):
    chains = {}
    for namespace, asserted in sorted(assertions.items()):
        # A current observation must explicitly assert the same head. A
        # superseded observation can describe an earlier head without voting.
        chain, reference = asserted[0]
        known = {event.key: event for event in chain}
        for other, other_reference in asserted[1:]:
            if other != chain:
                same_path = other[0] in chain or chain[0] in other
                inconsistent_fact = any(event.key in known and known[event.key] != event for event in other)
                reason = Reason.CONFLICT if same_path or inconsistent_fact else Reason.BRANCH
                diagnostics.append(Diagnostic(reason, (*namespace, reference[1], other_reference[1])))
        chains[namespace] = chain
    return chains


def _check_overlap(observations, qualified, chains, diagnostics):
    # A complete assertion must explicitly account for each active event in
    # its qualified range. Index heads once, then use two binary searches per range.
    by_mapping = {}
    for chain in chains.values():
        head = chain[0]
        if head.kind is ActionKind.SPLIT:
            by_mapping.setdefault(head.scope.mapping_version, []).append((head.day, _event(head)))
    for active in by_mapping.values():
        active.sort()
    days_by_mapping = {key: [day for day, _ in active] for key, active in by_mapping.items()}
    by_observation = {(e.mapping.version, e.observation): e for e in observations}
    for coverage in qualified:
        key = coverage.mapping, coverage.observation
        expected = by_mapping.get(coverage.mapping, ())
        days = days_by_mapping.get(coverage.mapping, ())
        # Compare counts first to avoid traversing all expected events for a
        # false complete-empty assertion.
        actual = sorted((e.day, _event(e)) for chain in event_chains(by_observation[key].scoped_events())
                        if (e := chain[0]).kind is ActionKind.SPLIT)
        actual_days = [day for day, _ in actual]
        for span in coverage.intervals:
            expected_start = bisect_left(days, span.start)
            actual_start = bisect_left(actual_days, span.start)
            expected_end = bisect_right(days, span.end)
            actual_end = bisect_right(actual_days, span.end)
            if (expected_end - expected_start != actual_end - actual_start
                    or list(expected[expected_start:expected_end]) != actual[actual_start:actual_end]):
                diagnostics.append(Diagnostic(Reason.CONFLICT, key, span))


def _bridge_bindings(bridges, diagnostics):
    by_event = {}
    bridged_members = set()
    invalid_bridge = duplicate_bridge = False
    for bridge in bridges:
        if (type(bridge.event) is not EventReference or not _ids(*_reference(bridge.event))
                or type(bridge.parent) is not ParentIdentity
                or type(bridge.parent.database_id) is not bytes
                or type(bridge.parent.instrument) is not int
                or type(bridge.parent.projection_id) is not int
                or type(bridge.member_id) is not int
                or type(bridge.ratio_bits) is not bytes
                or type(bridge.historical_mapping) is not HistoricalMapping
                or type(bridge.day) is not date):
            invalid_bridge = True
            continue
        if bridge.event in by_event or bridge.member_id in bridged_members:
            duplicate_bridge = True
        by_event[bridge.event] = bridge
        bridged_members.add(bridge.member_id)
    if invalid_bridge:
        diagnostics.append(Diagnostic(Reason.BRIDGE, ("bridge binding",)))
    if duplicate_bridge:
        diagnostics.append(Diagnostic(Reason.BRIDGE, ("ambiguous bridge event",)))
    return None if invalid_bridge or duplicate_bridge else by_event


def _project(source, chains, mappings, required, bridges, diagnostics):
    members = {}
    legacy_ids = set()
    accepted_events = {}
    malformed = set()
    text_length = 0
    for member in source.parent_members:
        if type(member) is LegacyMember:
            if (type(member.original_id) is not int
                    or type(member.ratio_bits) is not bytes or len(member.ratio_bits) != 8
                    or type(member.source) is not str or type(member.fetched_at) is not str):
                malformed.add("legacy member")
                continue
            ratio, = unpack(">d", member.ratio_bits)
            if not isfinite(ratio) or ratio <= 0:
                malformed.add("legacy ratio")
                continue
            if max(len(member.source), len(member.fetched_at)) > MAX_PROVENANCE_BYTES:
                raise InputError(Reason.LIMIT, "accepted member provenance")
            source_bytes = len(member.source.encode("utf-8"))
            timestamp_bytes = len(member.fetched_at.encode("utf-8"))
            if max(source_bytes, timestamp_bytes) > MAX_PROVENANCE_BYTES:
                raise InputError(Reason.LIMIT, "accepted member provenance")
            text_length += source_bytes + timestamp_bytes
            if text_length > MAX_CANONICAL_BYTES:
                raise InputError(Reason.LIMIT, "accepted member provenance")
            if member.original_id in legacy_ids:
                malformed.add("duplicate legacy member")
            legacy_ids.add(member.original_id)
        elif (type(member) is not SyntheticMember or type(member.action) is not Action
              or member.action.kind is not ActionKind.SPLIT or member.action.scope is None
              or member.action.scope.listing.instrument != source.parent.instrument
              or not _ids(member.action.event, member.action.version, *(member.action.replaces or ()),
                          member.action.scope.mapping_version, member.action.scope.provider_listing,
                          member.action.scope.provider, member.action.scope.contract,
                          *_listing(member.action.scope.listing))):
            malformed.add("accepted member")
            continue
        else:
            key = _logical_event(member.action)
            if key in accepted_events:
                malformed.add("duplicate active event")
            accepted_events[key] = member
        day = _day(member)
        if type(day) is not date or day in members:
            malformed.add("accepted slot")
            continue
        members[day] = member
    if malformed:
        diagnostics.extend(Diagnostic(Reason.MALFORMED, (reason,)) for reason in sorted(malformed))
        return (), ()
    if bridges is None:
        return (), ()
    changes = []
    removals = set()
    additions = {}
    for chain in chains.values():
        head = chain[0]
        ref = _event(head)
        references = (ref.mapping, ref.event, ref.version)
        if head.kind is ActionKind.UNSUPPORTED:
            continue
        bridge = bridges.pop(ref, None)
        target_day = bridge.day if bridge is not None else head.day
        accepted = accepted_events.get(_logical_event(head))
        if accepted is not None:
            if bridge is not None:
                diagnostics.append(Diagnostic(Reason.BRIDGE, references))
                continue
            if accepted.action == head:
                continue
            if accepted.action not in chain[1:]:
                diagnostics.append(Diagnostic(Reason.PREDECESSOR, references))
                continue
            target_day = accepted.action.day
        elif bridge is None:
            for predecessor in chain[1:]:
                prior = members.get(predecessor.day)
                if isinstance(prior, LegacyMember):
                    target_day = predecessor.day
                    break
        current = members.get(target_day)
        cancellation = head.kind is ActionKind.CANCELLATION
        intent = Intent.CANCEL if cancellation else Intent.REPLACE
        if bridge is not None:
            if (not isinstance(current, LegacyMember) or bridge.parent != source.parent
                    or bridge.member_id != current.original_id or bridge.ratio_bits != current.ratio_bits
                    or bridge.day != head.day or bridge.action_kind is not ActionKind.SPLIT
                    or bridge.historical_mapping != mappings[ref.mapping]
                    or bridge.intent is not intent or type(bridge.policy_version) is not int
                    or bridge.policy_version != POLICY_VERSION
                    or bridge.predecessors != tuple(map(_event, chain[1:]))):
                diagnostics.append(Diagnostic(Reason.BRIDGE, references))
                continue
        elif isinstance(current, LegacyMember):
            diagnostics.append(Diagnostic(Reason.BRIDGE, references, Interval(target_day, target_day)))
            continue
        elif isinstance(current, SyntheticMember):
            if current.action == head:
                continue
            if current.action not in chain[1:]:
                diagnostics.append(Diagnostic(Reason.SLOT, references, Interval(target_day, target_day)))
                continue
        elif cancellation:
            diagnostics.append(Diagnostic(Reason.PREDECESSOR, references))
            continue
        if not all(any(span.start <= day <= span.end for span in required)
                   for day in (target_day, head.day)):
            diagnostics.append(Diagnostic(Reason.GAP, references))
            continue
        if target_day in removals or (not cancellation and head.day in additions):
            diagnostics.append(Diagnostic(Reason.SLOT, references, Interval(head.day, head.day)))
            continue
        if current is not None:
            removals.add(target_day)
        if not cancellation:
            additions[head.day] = SyntheticMember(head)
        changes.append(Change(intent if current is not None else Intent.ADD, current, chain, bridge))
    for ref in sorted(bridges):
        diagnostics.append(Diagnostic(Reason.BRIDGE, (ref.mapping, ref.event, ref.version)))
    retained = {day: member for day, member in members.items() if day not in removals}
    for day in sorted(retained.keys() & additions.keys()):
        diagnostics.append(Diagnostic(Reason.SLOT, (), Interval(day, day)))
    all_members = retained | additions
    if len(all_members) > MAX_MEMBERS:
        raise InputError(Reason.LIMIT, "proposed members")
    return tuple(all_members[day] for day in sorted(all_members)), tuple(sorted(
        changes, key=lambda change: (change.lineage[0].day, _event(change.lineage[0]))
    ))


def reconcile(source: ReconciliationInput) -> Result:
    snapshot = None
    try:
        if type(source) is not ReconciliationInput:
            raise InputError(Reason.MALFORMED, "input")
        _bounds(source)
        required = requirement_intervals(source.scope)
        parent = source.parent
        snapshot = source.snapshot
        if (type(snapshot) is not SnapshotContext or type(snapshot.revision) is not int
                or not 0 <= snapshot.revision < 2**63 or type(snapshot.write_epoch) is not bytes
                or len(snapshot.write_epoch) != 16 or not any(snapshot.write_epoch)):
            snapshot = None
            raise InputError(Reason.INVALID_SNAPSHOT)
        if (type(parent) is not ParentIdentity or type(parent.instrument) is not int
                or parent.instrument != source.scope.listing.instrument
                or type(parent.database_id) is not bytes or len(parent.database_id) != 16
                or not any(parent.database_id)
                or parent.projection_id is None and source.parent_members
                or parent.projection_id is not None and type(parent.projection_id) is not int):
            raise InputError(Reason.MALFORMED, "accepted parent")
        diagnostics = []
        mappings = _identity(source, required, diagnostics)
        supplied = _immutable_observations(source, diagnostics)
        bridges = _bridge_bindings(source.bridges, diagnostics)
        if any(item.reason in (Reason.MALFORMED, Reason.IMMUTABLE) for item in diagnostics):
            return blocked(diagnostics, snapshot)
        observations, qualified, assertions = _observations(source, supplied, required, mappings, diagnostics)
        covered = _union(tuple(span for item in qualified for span in item.intervals))
        diagnostics.extend(Diagnostic(Reason.GAP, (), span) for span in _gaps(required, covered))
        chains = _lineages(assertions, diagnostics)
        _check_overlap(observations, qualified, chains, diagnostics)
        members, changes = _project(source, chains, mappings, required, bridges, diagnostics)
        if diagnostics:
            return blocked(diagnostics, snapshot)
        scope = Scope(source.scope.listing, tuple(sorted(source.scope.coverage)),
                      tuple(sorted(source.scope.acquisition_days)), source.scope.clock)
        candidate = Candidate(parent, scope, tuple(mappings[key] for key in sorted(mappings)),
                              observations, qualified, members, changes)
        digest = sha256(canonical_candidate(candidate)).hexdigest()
        return Result(Outcome.RECONCILED_UNASSESSED, (), snapshot, candidate, digest)
    except InputError as error:
        return blocked((error.diagnostic,), snapshot)
    except (TypeError, ValueError, OverflowError):
        return blocked((Diagnostic(Reason.MALFORMED),), snapshot)


def blocked(diagnostics, snapshot=None):
    ordered = tuple(sorted(set(diagnostics), key=lambda d: (
        d.reason, d.references, d.interval.start if d.interval else date.min,
        d.interval.end if d.interval else date.min, d.interval is not None,
    )))
    return Result(Outcome.NO_ELIGIBLE_CANDIDATE, ordered, snapshot)


def _listing(value):
    return (str(value.instrument), value.security, value.listing, value.mic, value.currency, value.asset_type)


def _parent(value):
    return value.database_id.hex(), str(value.instrument), _integer(value.projection_id)


def _integer(value):
    return str(value) if value is not None else None


def _date(value):
    return value.isoformat() if value is not None else None


def _clock(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _span(value):
    return _date(value.start), _date(value.end)


def _decimal(value):
    if value is None:
        return None
    _, digits, exponent = value.as_tuple()
    original = "".join(map(str, digits))
    coefficient = original.rstrip("0")
    return coefficient, str(exponent + len(original) - len(coefficient))


def _action(value):
    scope = value.scope
    return ((_listing(scope.listing), scope.provider, scope.provider_listing, scope.contract, scope.mapping_version),
            value.event, value.version, _date(value.day), value.kind,
            value.replaces, _decimal(value.before), _decimal(value.after))


def _member(value):
    if value is None:
        return None
    if isinstance(value, LegacyMember):
        return "legacy", str(value.original_id), _date(value.day), value.ratio_bits.hex(), value.source, value.fetched_at
    return "synthetic", _action(value.action)


def _reference(value):
    return value.mapping, value.event, value.version


def _bridge(value):
    if value is None:
        return None
    return (_parent(value.parent), str(value.member_id), _date(value.day), value.action_kind,
            value.ratio_bits.hex(), _mapping(value.historical_mapping), _reference(value.event),
            tuple(map(_reference, value.predecessors)), value.intent, str(value.policy_version))


def _mapping(value):
    mapping = value.mapping
    return (mapping.version, _listing(mapping.listing), value.listing_version, _span(value.listing_validity),
            mapping.provider, mapping.provider_listing, mapping.symbol, _span(mapping.valid),
            mapping.state, mapping.listing_level)


def _observation(value):
    return (value.mapping.version, value.observation, _span(value.covered), _clock(value.observed),
            _date(value.final_through), value.completeness, value.origin, value.closure, value.conflict,
            value.superseded, value.reconciliation,
            tuple(_action(e) for e in sorted(value.scoped_events(), key=_event)))


def canonical_candidate(candidate: Candidate) -> bytes:
    """Encode portable semantic facts, excluding revision, epoch and binary64 derivations."""
    scope = candidate.scope
    value = (
        "riskengine.reconciliation-candidate", 1, _parent(candidate.parent), _listing(scope.listing),
        (*scope.contract[:-1], str(scope.contract[-1])), str(scope.policy_version), _clock(scope.clock),
        tuple((_date(r.anchor), _date(r.cutoff)) for r in scope.coverage),
        tuple(map(_date, scope.acquisition_days)), tuple(map(_mapping, candidate.mappings)),
        tuple(map(_observation, candidate.observations)),
        tuple((q.mapping, q.observation, tuple(map(_span, q.intervals))) for q in candidate.qualified),
        tuple(map(_member, candidate.members)),
        tuple((c.intent, _member(c.prior), tuple(map(_action, c.lineage)), _bridge(c.bridge))
              for c in candidate.changes),
    )
    output = bytearray()
    encoder = json.JSONEncoder(ensure_ascii=True, separators=(",", ":"))
    for chunk in encoder.iterencode(value):
        if len(output) + len(chunk) > MAX_CANONICAL_BYTES:
            raise InputError(Reason.LIMIT, "canonical bytes")
        output.extend(chunk.encode("ascii"))
    return bytes(output)
