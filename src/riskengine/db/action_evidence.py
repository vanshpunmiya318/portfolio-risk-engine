"""Pure corporate-action evidence checks. Live admission is disabled."""

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
import math


class IdentityState(StrEnum):
    UNVERIFIED = "unverified"
    VERIFIED = "verified"
    DISPUTED = "disputed"


class Completeness(StrEnum):
    UNKNOWN = "unknown"
    EVENTS_ONLY = "events_only"
    PARTIAL = "partial"
    EVENT_FREE = "complete_event_free"
    WITH_EVENTS = "complete_with_events"


class Origin(StrEnum):
    LEGACY = "legacy"
    SYNTHETIC = "synthetic"
    PROVIDER = "provider"


class ActionKind(StrEnum):
    SPLIT = "split"
    UNSUPPORTED = "unsupported"
    CANCELLATION = "cancellation"


@dataclass(frozen=True, order=True)
class Interval:
    start: date
    end: date

    def __post_init__(self):
        if type(self.start) is not date or type(self.end) is not date or self.end < self.start:
            raise ValueError("invalid_interval")

    def overlap(self, other: "Interval") -> "Interval | None":
        start, end = max(self.start, other.start), min(self.end, other.end)
        return Interval(start, end) if start <= end else None


def exposure_after(anchor: date, cutoff: date) -> Interval | None:
    Interval(anchor, cutoff)
    return Interval(anchor + timedelta(days=1), cutoff) if cutoff > anchor else None


@dataclass(frozen=True)
class Listing:
    instrument: int
    security: str
    listing: str
    mic: str
    currency: str
    asset_type: str

    def __post_init__(self):
        if type(self.instrument) is not int or self.instrument <= 0 or any(
            type(value) is not str or not value.strip()
            for value in (self.security, self.listing, self.mic, self.currency, self.asset_type)
        ):
            raise ValueError("invalid_listing")

    @property
    def supported(self):
        return (self.currency == "USD" and self.asset_type in {"common_stock", "etf"}
                and self.mic in {"XNAS", "XNYS", "ARCX"})


@dataclass(frozen=True)
class Mapping:
    listing: Listing
    provider: str
    provider_listing: str
    symbol: str
    version: str
    valid: Interval
    state: IdentityState
    listing_level: bool

    def __post_init__(self):
        if (type(self.listing) is not Listing or type(self.valid) is not Interval
                or type(self.state) is not IdentityState or type(self.listing_level) is not bool
                or any(type(x) is not str or not x.strip()
                       for x in (self.provider, self.provider_listing, self.symbol, self.version))):
            raise ValueError("invalid_mapping")


def validate_mappings(mappings: tuple[Mapping, ...]) -> None:
    """Reject ambiguous active aliases and identity bindings within overlapping dates."""
    versions = {}
    for i, mapping in enumerate(mappings):
        key = mapping.provider, mapping.listing.instrument, mapping.version
        if key in versions and versions[key] != mapping:
            raise ValueError("mapping_conflict")
        versions[key] = mapping
        for previous in mappings[:i]:
            if (mapping == previous or mapping.provider != previous.provider
                    or not mapping.valid.overlap(previous.valid)):
                continue
            if (mapping.provider_listing == previous.provider_listing
                    or mapping.listing.instrument == previous.listing.instrument
                    or (mapping.listing.mic, mapping.symbol.upper())
                    == (previous.listing.mic, previous.symbol.upper())):
                raise ValueError("mapping_conflict")


@dataclass(frozen=True)
class EventScope:
    listing: Listing
    provider: str
    provider_listing: str
    contract: str
    mapping_version: str

    def __post_init__(self):
        if type(self.listing) is not Listing or any(
            type(v) is not str or not v.strip()
            for v in (self.provider, self.provider_listing, self.contract, self.mapping_version)
        ):
            raise ValueError("invalid_event_scope")

    @classmethod
    def from_mapping(cls, mapping: Mapping, contract: str):
        return cls(mapping.listing, mapping.provider, mapping.provider_listing, contract, mapping.version)


@dataclass(frozen=True)
class Action:
    event: str
    version: str
    day: date
    kind: ActionKind
    before: Decimal | None = None
    after: Decimal | None = None
    replaces: tuple[str, str] | None = None
    scope: EventScope | None = None

    def __post_init__(self):
        if (type(self.day) is not date or type(self.kind) is not ActionKind
                or any(type(x) is not str or not x.strip() for x in (self.event, self.version))):
            raise ValueError("invalid_event")
        if self.replaces is not None and (
            type(self.replaces) is not tuple or len(self.replaces) != 2 or
            any(type(x) is not str or not x.strip() for x in self.replaces) or
            self.replaces[0] != self.event or self.replaces == self.key
        ):
            raise ValueError("invalid_lineage")
        if self.kind is ActionKind.SPLIT:
            self.multiplier()
        elif self.before is not None or self.after is not None:
            raise ValueError("invalid_ratio")
        if self.kind is ActionKind.CANCELLATION and self.replaces is None:
            raise ValueError("invalid_lineage")
        if self.scope is not None and type(self.scope) is not EventScope:
            raise ValueError("invalid_event_scope")

    @property
    def key(self):
        return self.event, self.version

    def bind(self, scope: EventScope):
        if self.scope is not None and self.scope != scope:
            raise ValueError("event_scope_mismatch")
        return self if self.scope is not None else replace(self, scope=scope)

    def ratio(self) -> Fraction:
        return Fraction(self.after) / Fraction(self.before)

    def multiplier(self) -> float:
        if self.kind is not ActionKind.SPLIT:
            raise ValueError("unsupported_action")
        for component in (self.before, self.after):
            if (type(component) is not Decimal or not component.is_finite() or component <= 0
                    or len(component.as_tuple().digits) > 128 or abs(component.adjusted()) > 350
                    or abs(component.as_tuple().exponent) > 478):
                raise ValueError("invalid_ratio")
        ratio = self.ratio()
        try:
            result = float(ratio)
        except OverflowError as error:
            raise ValueError("unrepresentable_ratio") from error
        if not math.isfinite(result) or result < float.fromhex("0x1p-1022") or (result == 1 and ratio != 1):
            raise ValueError("unrepresentable_ratio")
        return result


def event_chains(events: tuple[Action, ...]) -> tuple[tuple[Action, ...], ...]:
    """Keep head-first lineages, including tombstones, in their original namespace."""
    by_key = {}
    successors = {}
    for event in events:
        key = event.scope, event.key
        if key in by_key and by_key[key] != event:
            raise ValueError("event_conflict")
        by_key[key] = event
    for key, event in by_key.items():
        if event.replaces is not None:
            predecessor = event.scope, event.replaces
            if predecessor not in by_key or predecessor in successors:
                raise ValueError("event_conflict")
            successors[predecessor] = key
    current = [key for key in by_key if key not in successors]
    seen = set()
    chains = []
    for key in current:
        chain = []
        while key not in seen:
            seen.add(key)
            event = by_key[key]
            chain.append(event)
            if event.replaces is None:
                break
            key = event.scope, event.replaces
        chains.append(tuple(chain))
    if len(seen) != len(by_key) or len({(scope, key[0]) for scope, key in current}) != len(current):
        raise ValueError("event_conflict")
    return tuple(chains)


def relevant_chains(chains, span: Interval):
    return tuple(chain for chain in chains if any(span.start <= event.day <= span.end for event in chain))


def _active_actions(chains, starting=None, through=None):
    heads = (chain[0] for chain in chains)
    active = tuple(sorted((e for e in heads if e.kind is not ActionKind.CANCELLATION
                          and (starting is None or e.day >= starting)
                          and (through is None or e.day <= through)), key=lambda e: (e.day, e.key)))
    if any(e.kind is not ActionKind.SPLIT for e in active):
        raise ValueError("unsupported_action")
    if len({e.day for e in active}) != len(active):
        raise ValueError("ambiguous_same_day_actions")
    return active


def normalize_actions(events: tuple[Action, ...], *, starting: date | None = None,
                      through: date | None = None) -> tuple[Action, ...]:
    """Resolve explicit revisions only. One accepted split per date is representable."""
    return _active_actions(event_chains(events), starting, through)


@dataclass(frozen=True)
class Evidence:
    observation: str
    mapping: Mapping
    contract: str
    covered: Interval
    observed: datetime
    final_through: date | None
    completeness: Completeness
    origin: Origin
    closure: str | None = None
    events: tuple[Action, ...] = ()
    conflict: bool = False
    superseded: bool = False
    reconciliation: bool = False

    def __post_init__(self):
        if (type(self.mapping) is not Mapping or type(self.covered) is not Interval
                or type(self.completeness) is not Completeness or type(self.origin) is not Origin
                or type(self.observed) is not datetime or self.observed.utcoffset() is None
                or self.final_through is not None and type(self.final_through) is not date
                or any(type(x) is not bool for x in (self.conflict, self.superseded, self.reconciliation))
                or type(self.events) is not tuple or any(type(e) is not Action for e in self.events)
                or any(type(x) is not str or not x.strip() for x in (self.observation, self.contract))
                or self.covered.overlap(self.mapping.valid) != self.covered):
            raise ValueError("invalid_evidence")

    def scoped_events(self):
        scope = EventScope.from_mapping(self.mapping, self.contract)
        return tuple(event.bind(scope) for event in self.events)


@dataclass(frozen=True)
class FixturePolicy:
    """Explicit synthetic contract. It cannot grant production trust."""
    provider: str
    contract: str
    maximum_age: timedelta
    execution_convention: str = "split_before_trades"

    def __post_init__(self):
        if (not self.provider or not self.contract or type(self.maximum_age) is not timedelta
                or self.maximum_age <= timedelta(0) or self.execution_convention != "split_before_trades"):
            raise ValueError("invalid_fixture_policy")


@dataclass(frozen=True)
class Admission:
    reasons: tuple[str, ...]
    contributors: tuple[Evidence, ...] = ()
    actions: tuple[Action, ...] = ()
    lineage: frozenset[tuple[Action, ...]] = frozenset()
    assertions: frozenset[tuple[Action, ...]] = frozenset()
    acquisition: Mapping | None = None

    @property
    def accepted(self):
        return not self.reasons


def admit_production(_evidence: tuple[Evidence, ...] = ()) -> Admission:
    """There is no live trust root or producer in this phase."""
    return Admission(("production_admission_disabled",))


def admit_fixture(requirement: Interval | None, listing: Listing, mappings: tuple[Mapping, ...],
                  evidence: tuple[Evidence, ...], *, policy: FixturePolicy, now: datetime,
                  execution_day: date | None = None) -> Admission:
    """Use exact fixture scope and union calendar intervals without changing provenance."""
    if type(policy) is not FixturePolicy or type(now) is not datetime or now.utcoffset() is None:
        raise ValueError("invalid_fixture_policy")
    if execution_day is not None and type(execution_day) is not date:
        raise ValueError("invalid_execution_date")
    boundary = Interval(execution_day, execution_day) if execution_day is not None else None
    dated = tuple(m for m in mappings if m.provider == policy.provider
                  and (requirement is None and boundary is None
                       or requirement is not None and m.valid.overlap(requirement)
                       or boundary is not None and m.valid.overlap(boundary)))
    own = tuple(m for m in dated if m.listing.instrument == listing.instrument)
    provider_keys = {m.provider_listing for m in own}
    aliases = {(m.listing.mic, m.symbol.upper()) for m in own}
    relevant = tuple(m for m in dated if m.listing.instrument == listing.instrument
                     or m.provider_listing in provider_keys
                     or (m.listing.mic, m.symbol.upper()) in aliases)
    try:
        validate_mappings(relevant)
    except ValueError as error:
        return Admission((str(error),))
    scoped = tuple(m for m in own if m.listing == listing
                   and m.state is IdentityState.VERIFIED and m.listing_level)
    if not listing.supported or not scoped:
        return Admission(("identity_unverified",))
    if any(e.origin is not Origin.SYNTHETIC and e.mapping in scoped and e.contract == policy.contract
           and (requirement is None and boundary is None
                or requirement is not None and e.covered.overlap(requirement)
                or boundary is not None and e.covered.overlap(boundary)) for e in evidence):
        return Admission(("non_synthetic_evidence",))
    acquisition = None
    if execution_day is not None:
        active = tuple(m for m in dict.fromkeys(scoped) if m.valid.overlap(boundary))
        if not active:
            return Admission(("identity_unverified",))
        acquisition = active[0]
        for e in evidence:
            if (e.mapping not in active or e.contract != policy.contract or e.superseded or e.observed > now
                    or not e.covered.start <= execution_day <= e.covered.end):
                continue
            if e.conflict or e.reconciliation:
                return Admission(("reconciliation_required" if e.reconciliation else "event_conflict",))
            try:
                normalize_actions(e.scoped_events(), starting=execution_day, through=execution_day)
            except ValueError as error:
                return Admission((str(error),))
    if requirement is None:
        return Admission((), acquisition=acquisition)
    reasons = set()
    segments = []
    observations = {}
    observed_chains = set()
    for e in evidence:
        span = requirement.overlap(e.covered)
        if span is None:
            continue
        if e.mapping not in scoped or e.contract != policy.contract:
            reasons.add("scope_mismatch")
            continue
        if e.observation in observations:
            if e != observations[e.observation]:
                return Admission(("observation_conflict",))
            continue
        observations[e.observation] = e
        if e.superseded:
            reasons.add("superseded")
            continue
        if e.observed > now:
            reasons.add("stale_evidence")
            continue
        if e.conflict or e.reconciliation:
            return Admission(("reconciliation_required" if e.reconciliation else "event_conflict",))
        try:
            chains = event_chains(e.scoped_events())
            applicable = relevant_chains(chains, span)
            _active_actions(applicable, span.start, span.end)
        except ValueError as error:
            return Admission((str(error),))
        observed_chains.update(applicable)
        if e.completeness not in {Completeness.EVENT_FREE, Completeness.WITH_EVENTS} or not (
            type(e.closure) is str and e.closure.strip()
        ):
            reasons.add(e.completeness.value if e.completeness in {
                Completeness.UNKNOWN, Completeness.EVENTS_ONLY, Completeness.PARTIAL
            } else "closure_missing")
            continue
        if now - e.observed > policy.maximum_age:
            reasons.add("stale_evidence")
            continue
        try:
            events = _active_actions(chains)
        except ValueError as error:
            return Admission((str(error),))
        if (bool(events) != (e.completeness is Completeness.WITH_EVENTS)
                or any(not e.covered.start <= event.day <= e.covered.end for event in events)):
            return Admission(("inconsistent_event_set",))
        if e.final_through is None or e.final_through < span.end:
            reasons.add("provisional_evidence")
            if e.final_through is None or e.final_through < span.start:
                continue
            span = Interval(span.start, e.final_through)
        segments.append((span, e, events, relevant_chains(chains, span)))

    segments.sort(key=lambda item: (item[0], item[1].observation))
    projected = {}
    keys = {e.mapping.provider_listing for _, e, _, _ in segments}
    if acquisition is not None:
        keys.add(acquisition.provider_listing)
    if len(keys) > 1:
        return Admission(("identity_continuity_unverified",))
    lineage = {}
    for i, (span, _, events, chains) in enumerate(segments):
        for chain in chains:
            key = chain[0].scope, chain[0].event
            if key in lineage and lineage[key] != chain:
                return Admission(("event_conflict",))
            lineage[key] = chain
        in_span = tuple(event for event in events if span.start <= event.day <= span.end)
        for event in in_span:
            if event.day in projected and projected[event.day] != event:
                return Admission(("event_conflict",))
            projected[event.day] = event
        for previous, _, prior, _ in segments[:i]:
            shared = span.overlap(previous)
            if shared and (
                tuple(e for e in in_span if shared.start <= e.day <= shared.end)
                != tuple(e for e in prior if shared.start <= e.day <= shared.end)
            ):
                return Admission(("event_conflict",))
    cursor = requirement.start.toordinal()
    for span, _, _, _ in segments:
        if span.start.toordinal() > cursor:
            break
        cursor = max(cursor, span.end.toordinal() + 1)
    assertions = frozenset(observed_chains)
    if cursor <= requirement.end.toordinal():
        return Admission(tuple(sorted(reasons | {"coverage_gap"})), assertions=assertions)
    heads = {}
    for chain in observed_chains:
        head = chain[0]
        key = head.scope, head.event
        known = lineage.get(key)
        if key in heads and heads[key] != chain:
            return Admission(("event_conflict",), assertions=assertions)
        heads[key] = chain
        if known != chain and (known is not None or head.kind is not ActionKind.CANCELLATION):
            return Admission(("event_conflict",), assertions=assertions)
    actions = tuple(sorted(projected.values(), key=lambda event: event.day))
    return Admission((), tuple(e for _, e, _, _ in segments), actions, frozenset(lineage.values()),
                     assertions, acquisition)
