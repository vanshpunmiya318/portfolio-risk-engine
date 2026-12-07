from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from itertools import permutations
import shutil
from struct import pack

import pytest

from riskengine.db import evidence_reconciliation as engine, evidence_snapshot as reader
from riskengine.db import lifecycle, maintenance
from riskengine.db.action_evidence import (
    Action, ActionKind, Completeness, Evidence, EventScope, IdentityState, Interval, Listing, Mapping, Origin,
)
from riskengine.db.connection import get_connection
from riskengine.db.evidence_encoding import CLOSURE_REFERENCE
from riskengine.db.evidence_intake import open_synthetic_intake
from test_database_private_v4 import v3
from test_evidence_intake import body, encode
from test_database_private_v5 import ENCODINGS
from test_local_access import issue_cookie, request, serving
from test_portfolio_management import call
from test_public_v3 import select
from test_public_v4 import xle
from test_public_v5 import managed_v4


DAY = date(2025, 12, 5)
PREVIOUS = DAY - timedelta(days=1)
BEFORE = DAY - timedelta(days=2)
NEXT = DAY + timedelta(days=1)
CLOCK = datetime(2025, 12, 6, tzinfo=timezone.utc)
LISTING = Listing(2, "S1", "L", "XNAS", "USD", "etf")
SPAN = Interval(date(2025, 1, 1), date(2025, 12, 31))
MAPPING = Mapping(LISTING, "synthetic", "PL", "Fix", "1", SPAN, IdentityState.VERIFIED, True)
HISTORICAL = engine.HistoricalMapping(MAPPING, "1", SPAN)
PARENT = engine.ParentIdentity(b"a" * 16, 2, None)
SCOPE = engine.Scope(LISTING, (engine.CoverageRequirement(BEFORE, DAY),), (), CLOCK)
CONTEXT = engine.SnapshotContext(1, b"e" * 16)
SPLIT = Action("event", "1", DAY, ActionKind.SPLIT, Decimal("1"), Decimal("2"))
UPDATE = Action("event", "2", DAY, ActionKind.SPLIT, Decimal("1"), Decimal("3"), ("event", "1"))
CANCEL = Action("event", "3", DAY, ActionKind.CANCELLATION, replaces=("event", "2"))
LEGACY = engine.LegacyMember(19, DAY, pack(">d", 2.0), " source ©\x00 ", "original")


def evidence(key="a", *, mapping=MAPPING, span=Interval(PREVIOUS, DAY), events=(), **overrides):
    active = engine.event_chains(events)
    defaults = dict(
        observation=key, mapping=mapping, contract="d3b3-fixture", covered=span, observed=CLOCK,
        final_through=span.end, completeness=(Completeness.WITH_EVENTS if any(
            chain[0].kind is not ActionKind.CANCELLATION for chain in active
        ) else Completeness.EVENT_FREE), origin=Origin.SYNTHETIC, closure=CLOSURE_REFERENCE, events=events,
    )
    return Evidence(**(defaults | overrides))


def source(*observations, scope=SCOPE, mappings=(HISTORICAL,), members=(), bridges=()):
    return engine.ReconciliationInput(scope, replace(PARENT, projection_id=1 if members else None),
                                      members, mappings, observations, CONTEXT, bridges)


def good(value):
    result = engine.reconcile(value)
    assert result.outcome is engine.Outcome.RECONCILED_UNASSESSED, result.diagnostics
    assert result.candidate is not None and result.semantic_fingerprint and not result.diagnostics
    return result


def reasons(value, *expected):
    result = engine.reconcile(value)
    assert result.outcome is engine.Outcome.NO_ELIGIBLE_CANDIDATE
    assert result.candidate is result.semantic_fingerprint is None
    assert set(expected) <= {diagnostic.reason for diagnostic in result.diagnostics}
    return result.diagnostics


EMPTY_BYTES = (
    b'["riskengine.reconciliation-candidate",1,["61616161616161616161616161616161","2",null],'
    b'["2","S1","L","XNAS","USD","etf"],["synthetic","d3b3-fixture","1","synthetic",'
    b'"explicit_historical_listing_v1","split_before_trades","fixture_marker_v1","604800"],'
    b'"1","2025-12-06T00:00:00.000000Z",[],[],[],[],[],[],[]]'
)
LEGACY_BYTES = (
    b'["riskengine.reconciliation-candidate",1,["61616161616161616161616161616161","2","1"],'
    b'["2","S1","L","XNAS","USD","etf"],["synthetic","d3b3-fixture","1","synthetic",'
    b'"explicit_historical_listing_v1","split_before_trades","fixture_marker_v1","604800"],'
    b'"1","2025-12-06T00:00:00.000000Z",[],[],[],[],[],'
    br'[["legacy","19","2025-12-05","4000000000000000"," source \u00a9\u0000 ","original"]],[]]'
)


def test_literal_empty_and_unchanged_projection_vector():
    result = good(source(scope=replace(SCOPE, coverage=())))
    candidate = result.candidate
    assert candidate.members == () and candidate.unchanged
    assert engine.canonical_candidate(candidate) == EMPTY_BYTES
    assert result.semantic_fingerprint == "0f010b45e9283f0feeaded1011b5be3c2ed41447705b6cc009a8fac6373d967e"
    legacy = good(source(scope=replace(SCOPE, coverage=()), members=(LEGACY,)))
    assert engine.canonical_candidate(legacy.candidate) == LEGACY_BYTES
    assert legacy.semantic_fingerprint == "5f3fbb0868c36f5d8f8e8ebbade5e1914ab05b4d8b3a4e8c5de5039534358eb6"


def test_permutation_and_decimal_spelling():
    first = evidence(events=(SPLIT, UPDATE))
    second = evidence("b", events=(UPDATE, SPLIT))
    scope = replace(SCOPE, coverage=(*SCOPE.coverage, engine.CoverageRequirement(PREVIOUS, DAY)))
    input_ = source(first, second, scope=scope)
    alternate = replace(first, events=(
        replace(UPDATE, after=Decimal("3.000")), replace(SPLIT, before=Decimal("1.0")),
    ))
    permutation = replace(input_, observations=(second, alternate),
                          scope=replace(scope, coverage=tuple(reversed(scope.coverage))),
                          snapshot=replace(CONTEXT, revision=99))
    a, b = good(input_), good(permutation)
    assert a.candidate == b.candidate and a.semantic_fingerprint == b.semantic_fingerprint
    assert a.snapshot != b.snapshot


def test_distinct_exact_components_and_bridge_intent_with_equal_slots():
    a = good(source(evidence(events=(SPLIT,))))
    close = replace(SPLIT, after=Decimal("2.00000000000000000000000001"))
    b = good(source(evidence(events=(close,))))
    retained = good(source(evidence(), members=(LEGACY,)))
    bridged = good(with_bridge((SPLIT,)))
    assert a.candidate.materialized_slots == b.candidate.materialized_slots
    assert a.semantic_fingerprint != b.semantic_fingerprint
    assert retained.candidate.materialized_slots == bridged.candidate.materialized_slots
    assert retained.semantic_fingerprint != bridged.semantic_fingerprint
    assert retained.candidate.members == (LEGACY,) and retained.candidate.unchanged


@pytest.mark.parametrize(("attributes", "reason"), [
    (dict(closure=None), engine.Reason.CLOSURE),
    (dict(closure="unknown"), engine.Reason.CLOSURE),
    (dict(final_through=PREVIOUS), engine.Reason.PROVISIONAL),
    (dict(observed=CLOCK + timedelta(microseconds=1)), engine.Reason.STALE),
    (dict(observed=CLOCK - timedelta(days=7, microseconds=1)), engine.Reason.STALE),
    (dict(completeness=Completeness.PARTIAL), engine.Reason.INCOMPLETE),
    (dict(conflict=True), engine.Reason.CONFLICT),
    (dict(reconciliation=True), engine.Reason.RECONCILIATION),
])
def test_relevant_unresolved_evidence_blocks_even_with_complete_observation(attributes, reason):
    a, b = evidence(), evidence("b", **attributes)
    assert reasons(source(a, b), reason) == reasons(source(b, a), reason)


def test_freshness_boundary_and_superseded_history():
    older = evidence("older", events=(SPLIT,), observed=CLOCK - timedelta(days=7, seconds=1),
                     conflict=True, superseded=True)
    current = evidence(events=(UPDATE, SPLIT), observed=CLOCK - timedelta(days=7))
    candidate = good(source(current, older)).candidate
    assert candidate.members[0].action.version == "2"
    assert {item.observation for item in candidate.observations} == {"a", "older"}
    reasons(source(older), engine.Reason.GAP)


def test_provisional_and_gap_diagnostics_cover_only_unqualified_suffix():
    diagnostics = reasons(source(evidence(final_through=PREVIOUS)), engine.Reason.PROVISIONAL, engine.Reason.GAP)
    assert diagnostics == (
        engine.Diagnostic(engine.Reason.GAP, (), Interval(DAY, DAY)),
        engine.Diagnostic(engine.Reason.PROVISIONAL, ("1", "a"), Interval(DAY, DAY)),
    )


def test_coverage_exact_bounds_empty_adjacent_overlap_and_gap():
    left = evidence(span=Interval(PREVIOUS, PREVIOUS))
    right = evidence("right", span=Interval(DAY, DAY))
    beyond = evidence("beyond", span=Interval(NEXT, NEXT), conflict=True)
    anchor = evidence("anchor", span=Interval(BEFORE, BEFORE), conflict=True)
    good(source(anchor, left, right, beyond))
    good(source(left, evidence("overlap"), right))
    diag = reasons(source(left, beyond), engine.Reason.GAP)
    assert engine.Diagnostic(engine.Reason.GAP, (), Interval(DAY, DAY)) in diag
    empty = replace(SCOPE, coverage=(engine.CoverageRequirement(DAY, DAY),), acquisition_days=(DAY,))
    assert not good(source(scope=empty)).candidate.qualified
    reasons(source(scope=empty, mappings=()), engine.Reason.IDENTITY)
    reasons(source(right, scope=replace(SCOPE, coverage=SCOPE.coverage * 2)), engine.Reason.MALFORMED)


def test_adjacent_mapping_identity_and_namespace():
    lmap = replace(MAPPING, valid=Interval(PREVIOUS, PREVIOUS))
    rmap = replace(MAPPING, valid=Interval(DAY, DAY), version="2")
    observations = (evidence(mapping=lmap, span=lmap.valid, events=(replace(SPLIT, day=PREVIOUS),)),
                    evidence(mapping=rmap, span=rmap.valid, events=(SPLIT,)))
    mappings = (replace(HISTORICAL, mapping=rmap), replace(HISTORICAL, mapping=lmap))
    assert len(good(source(*observations, mappings=mappings)).candidate.members) == 2
    changed = replace(rmap, provider_listing="different")
    wrong = replace(rmap, listing=replace(LISTING, security="wrong"))
    reasons(source(mappings=(replace(mappings[0], mapping=changed), mappings[1])), engine.Reason.CONTINUITY)
    reasons(source(mappings=(replace(mappings[0], mapping=wrong), mappings[1])), engine.Reason.IDENTITY)
    reasons(source(scope=replace(SCOPE, contract=("unknown",))), engine.Reason.CONTRACT)
    contract = (*SCOPE.contract[:-1], float(SCOPE.contract[-1]))
    reasons(source(scope=replace(SCOPE, contract=contract)), engine.Reason.CONTRACT)


def test_competing_lineage_missing_predecessor_unsupported_and_same_slot():
    a = evidence("a", events=(SPLIT, UPDATE))
    rival = evidence("rival", events=(SPLIT, replace(UPDATE, version="4")),
                     observed=CLOCK - timedelta(days=1))
    reasons(source(a, rival), engine.Reason.BRANCH)
    reasons(source(a, evidence("old", events=(SPLIT,))), engine.Reason.CONFLICT)
    missing = replace(a, events=(UPDATE,))
    reasons(source(missing), engine.Reason.PREDECESSOR)
    unsupported = Action("unrecognized", "1", DAY, ActionKind.UNSUPPORTED)
    reasons(source(evidence(events=(unsupported,))), engine.Reason.UNSUPPORTED)
    reasons(source(evidence(events=(SPLIT, replace(SPLIT, event="another")))), engine.Reason.SLOT)
    reasons(source(evidence("empty"), a), engine.Reason.CONFLICT)


def test_explicit_correction_cancellation_and_omission():
    bound = engine.EventReference
    accepted = engine.SyntheticMember(evidence(events=(SPLIT,)).scoped_events()[0])
    retained = good(source(evidence(), members=(accepted,))).candidate
    assert retained.members == (accepted,) and retained.unchanged
    corrected = good(source(evidence(events=(SPLIT, UPDATE)), members=(accepted,))).candidate
    assert corrected.changes[0].intent == engine.Intent.REPLACE
    cancelled = good(source(evidence(events=(SPLIT, UPDATE, CANCEL)), members=(accepted,))).candidate
    assert cancelled.members == () and not cancelled.unchanged
    assert cancelled.changes[0].intent == engine.Intent.CANCEL
    assert tuple(engine._event(e) for e in cancelled.changes[0].lineage) == tuple(
        bound("1", "event", str(version)) for version in (3, 2, 1)
    )


def with_bridge(events):
    obs = evidence(events=events)
    value = source(obs, members=(LEGACY,))
    chain, = engine.event_chains(obs.scoped_events())
    head = chain[0]
    bridge = engine.LegacyBridge(
        value.parent, LEGACY.original_id, DAY, ActionKind.SPLIT, LEGACY.ratio_bits, HISTORICAL,
        engine._event(head), tuple(map(engine._event, chain[1:])),
        engine.Intent.CANCEL if head.kind is ActionKind.CANCELLATION else engine.Intent.REPLACE,
    )
    return replace(value, bridges=(bridge,))


@pytest.mark.parametrize("events", [(SPLIT,), (SPLIT, UPDATE, CANCEL)])
def test_legacy_bridge_exact_and_required(events):
    value = with_bridge(events)
    assert good(value).candidate.changes[0].bridge == value.bridges[0]
    reasons(replace(value, bridges=()), engine.Reason.BRIDGE)
    bridge, = value.bridges
    for changes in (
        {"parent": PARENT}, {"member_id": 42}, {"day": NEXT}, {"ratio_bits": pack(">d", 3.0)},
        {"event": replace(bridge.event, mapping="wrong")},
        {"historical_mapping": replace(HISTORICAL, listing_version="wrong")},
        {"event": replace(bridge.event, version="missing")}, {"action_kind": ActionKind.UNSUPPORTED},
        {"ratio_bits": bytearray(bridge.ratio_bits)},
    ):
        reasons(replace(value, bridges=(replace(bridge, **changes),)), engine.Reason.BRIDGE)
    reasons(replace(value, bridges=(bridge, bridge)), engine.Reason.BRIDGE)
    other = replace(bridge, event=replace(bridge.event, event="unrelated"))
    reasons(replace(value, bridges=(bridge, other)), engine.Reason.BRIDGE)


def test_unaffected_members_kept_and_ordered():
    other = replace(LEGACY, day=BEFORE, original_id=18)
    value = with_bridge((SPLIT, UPDATE))
    a = good(replace(value, parent_members=(LEGACY, other)))
    b = good(replace(value, parent_members=(other, LEGACY)))
    assert a == b
    assert a.candidate.members[0] == other
    assert a.candidate.materialized_slots == ((BEFORE, pack(">d", 2)), (DAY, pack(">d", 3)))


@pytest.fixture
def managed(v3, tmp_path):
    path = managed_v4(v3, tmp_path)
    maintenance.migrate_database(path.parent, to_version=5)
    return path


def enter_evidence(path, *, instrument=1, observations=1, start=1):
    with open_synthetic_intake(path.parent, authorize=True) as grant:
        for i in range(start, start + observations):
            data = body(grant.context, op=i, rev=i - 1)
            data["listing"][0:3] = [instrument, f"S{instrument}", f"L{instrument}"]
            data["mapping"][2:5] = [f"PL{instrument}", f"Fix{instrument}", f"FIX{instrument}"]
            data["events"][0][-1] = "3"
            data["observation"][4:8] = ["complete_with_events", "synthetic", "2025-12-31", CLOSURE_REFERENCE]
            assert grant.submit(encode(data)).revision == i


def snapshot_scope(instrument=1):
    listing = replace(LISTING, instrument=instrument, security=f"S{instrument}", listing=f"L{instrument}")
    return replace(SCOPE, listing=listing)


def test_managed_inert_reconciliation_grant_and_revision(managed, monkeypatch):
    enter_evidence(managed)
    before = managed.read_bytes()
    with pytest.raises(engine.InputError, match="invalid_snapshot_context"):
        with reader.open_reconciliation_snapshot(managed.parent):
            pytest.fail("missing authority")
    with reader.open_reconciliation_snapshot(managed.parent, authorize=True) as load:
        value = load(snapshot_scope())
        assert value.snapshot.revision == 1
        member, = value.parent_members
        assert member.original_id == 19 and member.ratio_bits == pack(">d", 2)
        head, = value.observations[0].scoped_events()
        bridge = engine.LegacyBridge(value.parent, 19, DAY, ActionKind.SPLIT, member.ratio_bits, value.mappings[0],
                                     engine._event(head), (), engine.Intent.REPLACE)
        result = good(load(snapshot_scope(), bridges=(bridge,)))
        assert result.candidate.materialized_slots == ((DAY, pack(">d", 3)),)
        with ThreadPoolExecutor(1) as executor:
            assert executor.submit(load, snapshot_scope()).result().diagnostics[0].reason is engine.Reason.INVALID_SNAPSHOT
        assert load(snapshot_scope()) == value
    assert load(snapshot_scope()).diagnostics[0].reason is engine.Reason.INVALID_SNAPSHOT
    select(managed, monkeypatch)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        assert request(port, "/ready")[0] == call(port, cookie)[0] == 503
    assert managed.read_bytes() == before
    assert xle(managed) == (5, 10, 500, 50)


def test_cross_encoding_candidate_identity(v3, tmp_path, monkeypatch):
    # Bind each representation of the fixture to the same semantic database
    # identity. The encodings and physical file identities still differ.
    monkeypatch.setattr(lifecycle, "_fresh_database_id", lambda *excluded: b"c" * 16)
    digests = set()
    for encoding in ENCODINGS:
        root = tmp_path / encoding
        root.mkdir()
        donor = root / "copy.db"
        shutil.copyfile(v3, donor)
        path = managed_v4(donor, root, encoding)
        maintenance.migrate_database(path.parent, to_version=5)
        enter_evidence(path)
        with reader.open_reconciliation_snapshot(path.parent, authorize=True) as load:
            source = load(snapshot_scope())
            member, = source.parent_members
            event, = source.observations[0].scoped_events()
            bridge = engine.LegacyBridge(source.parent, member.original_id, DAY, ActionKind.SPLIT,
                                         member.ratio_bits, source.mappings[0], engine._event(event), (),
                                         engine.Intent.REPLACE)
            digests.add(good(replace(source, bridges=(bridge,))).semantic_fingerprint)
    assert len(digests) == 1


@pytest.mark.parametrize("shadow", ["temp", "attached"])
def test_snapshot_refuses_attached_database_or_temp_shadow(managed, shadow, monkeypatch):
    real = reader._read_snapshot

    @contextmanager
    def injected(path):
        with real(path) as db:
            if shadow == "temp":
                db.execute("CREATE TEMP TABLE evidence_observations (bad)")
            else:
                db.execute("ATTACH ':memory:' AS unrelated")
            yield db

    before = managed.read_bytes()
    monkeypatch.setattr(reader, "_read_snapshot", injected)
    with pytest.raises(engine.InputError, match="invalid_snapshot_context"):
        with reader.open_reconciliation_snapshot(managed.parent, authorize=True):
            pytest.fail("unsafe grant")
    assert managed.read_bytes() == before


def test_reader_preserves_existing_read_transaction(managed):
    before = managed.read_bytes()
    with closing(get_connection(managed, read_only=True)) as caller:
        caller.execute("BEGIN")
        caller.execute("SELECT count(*) FROM instruments").fetchone()
        with reader.open_reconciliation_snapshot(managed.parent, authorize=True) as load:
            assert load(snapshot_scope()).snapshot.revision == 0
        assert caller.in_transaction
        assert caller.execute("PRAGMA user_version").fetchone() == (5,)
    assert managed.read_bytes() == before


def test_reader_overflow_and_unrelated_evidence(managed, monkeypatch):
    enter_evidence(managed, observations=2)
    enter_evidence(managed, instrument=2, observations=3, start=3)
    monkeypatch.setattr(reader, "MAX_OBSERVATIONS", 2)
    with reader.open_reconciliation_snapshot(managed.parent, authorize=True) as load:
        scoped = load(snapshot_scope())
        assert scoped.snapshot.revision == 5 and len(scoped.observations) == 2
        overflow = load(snapshot_scope(2))
        assert overflow.diagnostics[0].reason is engine.Reason.LIMIT and overflow.candidate is None
        with monkeypatch.context() as budget:
            budget.setattr(reader, "SQL_STEP_INTERVAL", 1)
            budget.setattr(reader, "MAX_SCOPED_SQL_STEPS", 1)
            overflow = load(snapshot_scope())
            assert overflow.diagnostics == (engine.Diagnostic(engine.Reason.LIMIT, ("scoped SQLite work",)),)
        assert load(snapshot_scope()) == scoped


def test_pure_limits_and_invalid_snapshot(monkeypatch):
    value = source(evidence("a"), evidence("b"))
    monkeypatch.setattr(engine, "MAX_OBSERVATIONS", 2)
    good(value)
    reasons(replace(value, observations=(*value.observations, evidence("c"))), engine.Reason.LIMIT)
    reasons(replace(value, snapshot=replace(CONTEXT, revision=-1)), engine.Reason.INVALID_SNAPSHOT)
    monkeypatch.setattr(engine, "MAX_CANONICAL_BYTES", 16)
    reasons(value, engine.Reason.LIMIT)


def test_lineage_resource_limit_returns_no_partial_candidate(monkeypatch):
    monkeypatch.setattr(engine, "MAX_LINEAGE", 2)
    good(source(evidence(events=(SPLIT, UPDATE))))
    reasons(source(evidence(events=(SPLIT, UPDATE, CANCEL))), engine.Reason.LIMIT)


def test_mapping_containment_and_deterministic_malformed_observation():
    outside_listing = replace(HISTORICAL, listing_validity=Interval(PREVIOUS, DAY))
    reasons(source(evidence(), mappings=(outside_listing,)), engine.Reason.IDENTITY)
    a, b = evidence(), evidence(events=(SPLIT,))
    assert reasons(source(a, b), engine.Reason.IMMUTABLE) == reasons(source(b, a), engine.Reason.IMMUTABLE)


def test_reader_requires_v5(tmp_path):
    path = lifecycle.create_database(tmp_path / "v4", schema=4)
    maintenance.create_backup(path.parent)
    with pytest.raises(engine.InputError, match="invalid_snapshot_context"):
        with reader.open_reconciliation_snapshot(path.parent, authorize=True):
            pytest.fail("V4 granted")


def _durable_facts(path, declarations, *, instrument=1):
    with open_synthetic_intake(path.parent, authorize=True) as intake:
        for seq, (day, state, events, options) in enumerate(declarations, 1):
            raw = body(intake.context, op=seq, rev=seq - 1, events=events)
            raw["listing"][0:3] = [instrument, f"S{instrument}", f"L{instrument}"]
            raw["mapping"][2:5] = [f"PL{instrument}", f"Fix{instrument}", f"FIX{instrument}"]
            raw["observation"][1:3] = [day.isoformat()] * 2
            raw["observation"][4:8] = [state.value, "synthetic", day.isoformat(), CLOSURE_REFERENCE]
            if "final_through" in options:
                raw["observation"][6] = options["final_through"].isoformat()
            if options.get("superseded"):
                raw["observation"][9] = True
            if "mapping" in options:
                version, first, last = options["mapping"]
                raw["mapping"][1] = version
                raw["mapping"][5:7] = [first, last]
            assert intake.submit(encode(raw)).revision == seq


def _event_row(version="1", day=DAY, *, kind="split", predecessor=None, key="lineage"):
    ratio = ("1", "2") if kind == "split" else (None, None)
    return [key, version, day.isoformat(), kind, predecessor, *ratio]


def _durable_scope(*, instrument=1, cutoff=DAY):
    return replace(snapshot_scope(instrument), coverage=(engine.CoverageRequirement(PREVIOUS, cutoff),))


@pytest.mark.parametrize("unresolved", ["cancellation", "unsupported", "contradiction", "branches"])
def test_durable_assertions_affect_scope_outside_observation_window(managed, unresolved):
    first = _event_row()
    cancellation = _event_row("2", kind="cancellation", predecessor="1")
    cases = {
        "cancellation": (Completeness.EVENT_FREE, [first, cancellation], engine.Reason.BRIDGE),
        "unsupported": (Completeness.PARTIAL, [_event_row(kind="unsupported")], engine.Reason.UNSUPPORTED),
        "contradiction": (Completeness.EVENT_FREE, [first], engine.Reason.CONFLICT),
        "branches": (Completeness.EVENT_FREE, [first, cancellation], engine.Reason.BRANCH),
    }
    complete, events, expected = cases[unresolved]
    declarations = [(DAY, Completeness.EVENT_FREE, [], {}), (NEXT, complete, events, {})]
    if unresolved == "branches":
        declarations.append((NEXT, Completeness.EVENT_FREE, [
            first, _event_row("3", kind="cancellation", predecessor="1"),
        ], {}))
    _durable_facts(managed, declarations)
    original = managed.read_bytes()
    scope = _durable_scope()
    with reader.open_reconciliation_snapshot(managed.parent, authorize=True) as load:
        narrow = load(scope)
        wide = load(_durable_scope(cutoff=NEXT))
        assert len(narrow.observations) == len(declarations)
        assert reasons(narrow, expected) == reasons(replace(wide, scope=scope), expected)
        if unresolved == "cancellation":
            reasons(wide, engine.Reason.BRIDGE)
            member, = narrow.parent_members
            predecessor = engine.EventReference("1", "lineage", "1")
            bridge = engine.LegacyBridge(
                narrow.parent, member.original_id, DAY, ActionKind.SPLIT, member.ratio_bits,
                narrow.mappings[0], replace(predecessor, version="2"), (predecessor,), engine.Intent.CANCEL,
            )
            proposal = good(load(scope, bridges=(bridge,))).candidate
            assert proposal.members == () and proposal.changes[0].intent is engine.Intent.CANCEL
            assert len(proposal.qualified) == 1 and proposal.qualified[0].intervals == (Interval(DAY, DAY),)
    assert managed.read_bytes() == original and xle(managed) == (5, 10, 500, 50)


def test_durable_predecessor_and_irrelevant_memberships(managed):
    first = _event_row(day=PREVIOUS)
    second = _event_row("2", predecessor="1")
    _durable_facts(managed, [
        (PREVIOUS, Completeness.WITH_EVENTS, [first], {"superseded": True}),
        (DAY, Completeness.WITH_EVENTS, [first, second, _event_row(day=NEXT, kind="unsupported", key="extra")], {}),
        (NEXT, Completeness.PARTIAL, [_event_row(day=NEXT, kind="unsupported", key="unrelated")], {}),
    ], instrument=2)
    with reader.open_reconciliation_snapshot(managed.parent, authorize=True) as load:
        captured = load(_durable_scope(instrument=2))
        assert len(captured.observations) == 2
        assert captured.observations[0].superseded
        proposal = good(captured).candidate
        assert [action.day for action in proposal.changes[0].lineage] == [DAY, PREVIOUS]
        assert len(proposal.qualified) == 1


def test_durable_namespace_isolation_and_relevance_overflow(managed, monkeypatch):
    first_mapping = {"mapping": ("1", "2025-01-01", DAY.isoformat())}
    next_mapping = {"mapping": ("2", NEXT.isoformat(), "2025-12-31")}
    initial = _event_row()
    tombstone = _event_row("2", kind="cancellation", predecessor="1")
    _durable_facts(managed, [
        (DAY, Completeness.EVENT_FREE, [], first_mapping),
        (PREVIOUS, Completeness.EVENT_FREE, [initial, tombstone], first_mapping | {"final_through": DAY}),
        (NEXT, Completeness.PARTIAL, [_event_row(day=NEXT, kind="unsupported")], next_mapping),
    ])
    scope = _durable_scope()
    with reader.open_reconciliation_snapshot(managed.parent, authorize=True) as load:
        narrow = load(scope)
        assert len(narrow.mappings) == 1 and len(narrow.observations) == 2
        wide = load(_durable_scope(cutoff=NEXT))
        assert len(wide.observations) == 3
        assert reasons(narrow, engine.Reason.BRIDGE) == reasons(replace(wide, scope=scope), engine.Reason.BRIDGE)
        with monkeypatch.context() as limit:
            limit.setattr(reader, "MAX_OBSERVATIONS", 1)
            refused = load(scope)
            assert refused.diagnostics == (engine.Diagnostic(engine.Reason.LIMIT, ("observations",)),)
            assert refused.candidate is None
        assert load(scope) == narrow


def test_synthetic_parent_event_identity_and_cross_date_transition():
    before = replace(SPLIT, day=PREVIOUS)
    accepted = engine.SyntheticMember(evidence(events=(before,)).scoped_events()[0])
    revised = replace(UPDATE, day=DAY)
    current = evidence(events=(before, revised))
    base = source(current, members=(accepted,))
    result = good(base)
    assert result.candidate.materialized_slots == ((DAY, pack(">d", 3)),)
    transition, = result.candidate.changes
    assert transition.prior == accepted and transition.intent is engine.Intent.REPLACE
    assert [action.version for action in transition.lineage] == ["2", "1"]
    assert result == good(replace(base, observations=(replace(current, events=(revised, before)),)))
    narrow = replace(SCOPE, coverage=(engine.CoverageRequirement(PREVIOUS, DAY),))
    reasons(replace(base, scope=narrow), engine.Reason.GAP)
    old_only = replace(SCOPE, coverage=(engine.CoverageRequirement(BEFORE, PREVIOUS),))
    outside = replace(current, covered=Interval(DAY, DAY))
    old_empty = evidence("old-empty", span=Interval(PREVIOUS, PREVIOUS))
    reasons(replace(base, scope=old_only, observations=(old_empty, outside)), engine.Reason.GAP)
    unlinked = evidence(events=(replace(revised, replaces=None),))
    reasons(replace(base, observations=(unlinked,)), engine.Reason.PREDECESSOR)
    other = replace(LEGACY, day=DAY)
    reasons(replace(base, parent_members=(accepted, other)), engine.Reason.SLOT)
    rival = replace(current, observation="rival", events=(before, replace(revised, version="rival")))
    reasons(replace(base, observations=(current, rival)), engine.Reason.BRANCH)
    duplicate = engine.SyntheticMember(revised.bind(accepted.action.scope))
    reasons(replace(base, parent_members=(accepted, duplicate)), engine.Reason.MALFORMED)
    inconsistent_scope = replace(accepted.action.scope, provider_listing="contradictory")
    contradictory = engine.SyntheticMember(revised.bind(inconsistent_scope))
    reasons(replace(base, parent_members=(accepted, contradictory)), engine.Reason.IMMUTABLE)
    reasons(replace(base, observations=(), scope=replace(SCOPE, coverage=()),
                    parent_members=(accepted, contradictory)), engine.Reason.IMMUTABLE)
    independent = engine.SyntheticMember(revised.bind(replace(accepted.action.scope, mapping_version="2")))
    assert len(good(replace(base, scope=replace(SCOPE, coverage=()), observations=(),
                            parent_members=(accepted, independent))).candidate.members) == 2
    identical = replace(current, events=(before,))
    assert good(replace(base, observations=(identical,))).candidate.unchanged
    later = replace(revised, version="3", replaces=("event", "2"))
    multi = replace(current, events=(before, revised, later))
    assert len(good(replace(base, observations=(multi,))).candidate.changes[0].lineage) == 3
    tombstone = replace(CANCEL, day=PREVIOUS, replaces=("event", "1"))
    cancelled = replace(current, events=(before, tombstone), completeness=Completeness.EVENT_FREE)
    assert good(replace(base, observations=(cancelled,))).candidate.members == ()


@pytest.mark.parametrize("superseded", [False, True])
def test_immutable_event_facts_are_checked_before_votes(superseded):
    a = evidence("a", events=(SPLIT,), superseded=superseded)
    b = evidence("b", events=(replace(SPLIT, after=Decimal("3")),))
    assert reasons(source(a, b), engine.Reason.IMMUTABLE) == reasons(source(b, a), engine.Reason.IMMUTABLE)
    equal = replace(b, events=(replace(SPLIT, after=Decimal("2.00")),))
    good(source(equal, a))
    assert good(source(equal, equal)) == good(source(equal))


def test_immutable_listing_and_mapping_facts():
    left = replace(MAPPING, valid=Interval(PREVIOUS, PREVIOUS))
    right = replace(MAPPING, valid=Interval(DAY, DAY), version="2")
    first = replace(HISTORICAL, mapping=left, listing_validity=left.valid)
    second = replace(HISTORICAL, mapping=right, listing_validity=right.valid)
    a, b = evidence(mapping=left, span=left.valid), evidence("b", mapping=right, span=right.valid)
    assert reasons(source(a, b, mappings=(first, second)), engine.Reason.IMMUTABLE) == reasons(
        source(b, a, mappings=(second, first)), engine.Reason.IMMUTABLE,
    )
    other = replace(HISTORICAL, mapping=replace(MAPPING, symbol="OTHER"))
    reasons(source(evidence(), mappings=(other, HISTORICAL)), engine.Reason.IMMUTABLE)
    reasons(source(evidence(mapping=other.mapping), mappings=(HISTORICAL,)), engine.Reason.IMMUTABLE)


def test_malformed_parent_and_bridge_diagnostics_are_order_independent():
    a = replace(LEGACY, original_id=True)
    b = replace(LEGACY, original_id=20, day=PREVIOUS, ratio_bits=pack(">d", float("nan")))
    assert reasons(source(members=(a, b)), engine.Reason.MALFORMED) == reasons(
        source(members=(b, a)), engine.Reason.MALFORMED,
    )
    value = with_bridge((SPLIT,))
    valid, = value.bridges
    invalid = replace(valid, event=None)
    assert reasons(replace(value, bridges=(invalid, valid, valid)), engine.Reason.BRIDGE) == reasons(
        replace(value, bridges=(valid, valid, invalid)), engine.Reason.BRIDGE,
    )


def _july_input():
    first, last = date(2025, 7, 1), date(2025, 7, 5)
    listing = Listing(11, "S11", "L11", "XNYS", "USD", "etf")
    window = Interval(first, last)
    mapping = Mapping(listing, "synthetic", "P11", "FIX11", "m1", window, IdentityState.VERIFIED, True)
    scope = engine.Scope(listing, (engine.CoverageRequirement(first, date(2025, 7, 2)),), (),
                         datetime(2025, 7, 8, tzinfo=timezone.utc))
    return engine.ReconciliationInput(
        scope, engine.ParentIdentity(b"R" * 16, 11, 32), (),
        (engine.HistoricalMapping(mapping, "listing-one", window),), (),
        engine.SnapshotContext(1, b"E" * 16),
    )


@pytest.mark.parametrize("member_superseded,outside_superseded", [(False, True), (False, False), (True, True)])
def test_ancillary_identity_conflict_in_membership_only_cancellation(member_superseded, outside_superseded):
    value = _july_input()
    historical, = value.mappings
    mapping = historical.mapping
    day = date(2025, 7, 2)
    later, last = date(2025, 7, 4), date(2025, 7, 5)
    first = Action("alpha", "1", day, ActionKind.SPLIT, Decimal(1), Decimal(2))
    stop = Action("alpha", "2", day, ActionKind.CANCELLATION, replaces=("alpha", "1"))
    ancillary = replace(first, event="ancillary", day=last)
    coverage = evidence("coverage", mapping=mapping, span=Interval(day, day),
                        observed=value.scope.clock, final_through=last)
    membership = evidence("member-only", mapping=mapping, span=Interval(later, later),
                          observed=value.scope.clock, final_through=last, events=(first, stop, ancillary),
                          completeness=Completeness.EVENT_FREE, superseded=member_superseded)
    conflict = evidence("outside", mapping=mapping, span=Interval(last, last),
                        observed=value.scope.clock, events=(replace(ancillary, after=Decimal(3)),),
                        superseded=outside_superseded)
    legacy = engine.LegacyMember(1, day, pack(">d", 2), "historical", "2025")
    bridge = engine.LegacyBridge(value.parent, 1, day, ActionKind.SPLIT, legacy.ratio_bits, historical,
                                 engine.EventReference("m1", "alpha", "2"),
                                 (engine.EventReference("m1", "alpha", "1"),), engine.Intent.CANCEL)
    value = replace(value, parent_members=(legacy,), bridges=() if member_superseded else (bridge,))
    expected = (engine.Diagnostic(engine.Reason.IMMUTABLE, ("event", "m1", "ancillary", "1")),)
    for order in permutations((coverage, membership, conflict)):
        assert reasons(replace(value, observations=order), engine.Reason.IMMUTABLE) == expected
    agreeing = replace(conflict, events=(replace(ancillary, after=Decimal("2.00")),))
    control = good(replace(value, observations=(coverage, membership)))
    for order in permutations((coverage, membership, agreeing)):
        assert good(replace(value, observations=order)) == control
    assert [item.observation for item in control.candidate.qualified] == ["coverage"]
    if member_superseded:
        assert control.candidate.unchanged and control.candidate.members == (legacy,)
    else:
        assert control.candidate.members == ()
        change, = control.candidate.changes
        assert change.intent is engine.Intent.CANCEL and change.bridge == bridge
    assert [item.observation for item in control.candidate.observations] == ["coverage", "member-only"]


def test_immutable_validation_does_not_merge_same_local_keys_in_distinct_mappings():
    value = _july_input()
    historical, = value.mappings
    first, second = date(2025, 7, 2), date(2025, 7, 5)
    left = replace(historical.mapping, valid=Interval(first, first))
    right = replace(historical.mapping, version="m2", valid=Interval(second, second))
    a = Action("same", "1", first, ActionKind.SPLIT, Decimal(1), Decimal(2))
    b = replace(a, day=second, after=Decimal(3))
    observations = (
        evidence("same", mapping=left, span=left.valid, observed=value.scope.clock, events=(a,)),
        evidence("same", mapping=right, span=right.valid, observed=value.scope.clock, events=(b,)),
    )
    scope = replace(value.scope, coverage=(*value.scope.coverage, engine.CoverageRequirement(date(2025, 7, 4), second)))
    candidate = good(replace(value, scope=scope, observations=observations,
                             mappings=(replace(historical, mapping=left), replace(historical, mapping=right))))
    assert candidate.candidate.materialized_slots == ((first, pack(">d", 2)), (second, pack(">d", 3)))


def test_immutable_outside_observation_mapping_and_listing_identities():
    value = _july_input()
    historical, = value.mappings
    last = historical.listing_validity.end
    pair = dict(span=Interval(last, last), observed=value.scope.clock)
    a = evidence("id", mapping=historical.mapping, **pair)
    different_window = replace(a, covered=Interval(last - timedelta(days=1), last))
    assert reasons(replace(value, observations=(a, different_window)), engine.Reason.IMMUTABLE) == (
        engine.Diagnostic(engine.Reason.IMMUTABLE, ("observation", "m1", "id")),
    )
    changed_mapping = replace(a, mapping=replace(historical.mapping, symbol="OTHER"))
    assert reasons(replace(value, observations=(changed_mapping,)), engine.Reason.IMMUTABLE) == (
        engine.Diagnostic(engine.Reason.IMMUTABLE, ("mapping", "m1")),
    )
    changed_listing = replace(a, mapping=replace(historical.mapping, version="m2",
                                                 listing=replace(value.scope.listing, security="OTHER")))
    diagnostics = reasons(replace(value, observations=(changed_listing,)), engine.Reason.IDENTITY)
    assert engine.Diagnostic(engine.Reason.IDENTITY, ("unstable historical listing", "L11")) in diagnostics


def test_malformed_same_key_observations_keep_all_diagnostics_in_every_permutation():
    value = _july_input()
    mapping = value.mappings[0].mapping
    day = date(2025, 7, 2)
    action = Action("alpha", "1", day, ActionKind.SPLIT, Decimal(1), Decimal(2))
    good_row = evidence("duplicate", mapping=mapping, span=Interval(day, day),
                        events=(action,), observed=value.scope.clock)
    bad_clock = replace(good_row, events=(), completeness=Completeness.EVENT_FREE,
                        observed=value.scope.clock.astimezone(timezone(timedelta(hours=1))))
    bad_members = replace(good_row, events=(action, action))
    expected = (
        engine.Diagnostic(engine.Reason.MALFORMED, ("event membership", "m1", "duplicate")),
        engine.Diagnostic(engine.Reason.MALFORMED, ("observation", "m1", "duplicate")),
    )
    for order in permutations((bad_clock, bad_members)):
        assert reasons(replace(value, observations=order), engine.Reason.MALFORMED) == expected
    # Good rows sharing a key and membership may repeat without changing identity.
    assert good(replace(value, observations=(good_row, good_row))) == good(replace(value, observations=(good_row,)))
    bad_event = replace(good_row, events=(replace(action, event=" alpha"),))
    for order in permutations((bad_clock, bad_members, bad_event)):
        assert reasons(replace(value, observations=order), engine.Reason.MALFORMED) == (
            engine.Diagnostic(engine.Reason.MALFORMED, ("event identifier", "m1", "duplicate")), *expected,
        )
    conflict = replace(good_row, observed=bad_clock.observed, events=(replace(action, after=Decimal(3)),))
    bridge, = with_bridge((SPLIT,)).bridges
    invalid_bridge = replace(bridge, event=None)
    for obs in permutations((good_row, bad_members, conflict)):
        for bridges in ((invalid_bridge, bridge, bridge), (bridge, bridge, invalid_bridge)):
            assert reasons(replace(value, observations=obs, bridges=bridges),
                           engine.Reason.IMMUTABLE, engine.Reason.MALFORMED, engine.Reason.BRIDGE) == (
                engine.Diagnostic(engine.Reason.IMMUTABLE, ("event", "m1", "alpha", "1")),
                *expected,
                engine.Diagnostic(engine.Reason.BRIDGE, ("ambiguous bridge event",)),
                engine.Diagnostic(engine.Reason.BRIDGE, ("bridge binding",)),
            )
    assert reasons(replace(value, observations=(bad_clock,) * (engine.MAX_OBSERVATIONS + 1)),
                   engine.Reason.LIMIT) == (engine.Diagnostic(engine.Reason.LIMIT, ("observations",)),)


def test_immutable_mapping_bindings_of_unaffected_members():
    value = _july_input()
    mapping = value.mappings[0].mapping
    day, last = date(2025, 7, 2), date(2025, 7, 5)
    coverage = evidence("positive", mapping=mapping, span=Interval(day, day), observed=value.scope.clock)
    event = Action("retained", "1", last, ActionKind.SPLIT, Decimal(1), Decimal(2))
    scope = EventScope.from_mapping(mapping, coverage.contract)
    retained = engine.SyntheticMember(event.bind(scope))
    value = replace(value, observations=(coverage,), parent_members=(retained,))
    assert good(value).candidate.members == (retained,)

    mapping_conflict = engine.Diagnostic(engine.Reason.IMMUTABLE, ("mapping", "m1"))
    for changes in (
        {"provider_listing": "conflicting-provider-listing"},
        {"contract": "foreign-contract"},
        {"listing": replace(mapping.listing, currency="CAD")},
    ):
        altered = engine.SyntheticMember(event.bind(replace(scope, **changes)))
        assert reasons(replace(value, parent_members=(altered,)), engine.Reason.IMMUTABLE) == (mapping_conflict,)

    # An unaffected event can carry a different historical mapping without its record.
    independent = replace(scope, mapping_version="m2", provider_listing="P12", contract="historical-contract")
    older = engine.SyntheticMember(event.bind(independent))
    assert good(replace(value, parent_members=(older,))).candidate.members == (older,)
    altered = engine.SyntheticMember(event.bind(replace(independent, listing=replace(mapping.listing, security="S12"))))
    assert reasons(replace(value, parent_members=(altered,)), engine.Reason.IDENTITY) == (
        engine.Diagnostic(engine.Reason.IDENTITY, ("unstable historical listing", "L11")),
    )

    # The same local mapping version can also be used by a separate provider.
    other_provider = engine.SyntheticMember(event.bind(replace(independent, provider="other", mapping_version="m1")))
    assert good(replace(value, parent_members=(other_provider,))).candidate.members == (other_provider,)


@pytest.mark.parametrize("relevant,superseded", [(True, False), (False, False), (False, True)])
def test_immutable_mapping_bindings_of_observations(relevant, superseded):
    value = _july_input()
    mapping = value.mappings[0].mapping
    day, last = date(2025, 7, 2), date(2025, 7, 5)
    coverage = evidence("positive", mapping=mapping, span=Interval(day, day), observed=value.scope.clock)
    event = Action("anc", "1", last, ActionKind.SPLIT, Decimal(1), Decimal(2))
    off_window = evidence("wrong-contract", mapping=mapping, span=Interval(last, last),
                          events=(event,), observed=value.scope.clock, superseded=superseded)
    if relevant:
        off_window = replace(off_window, covered=Interval(day, last))
    expected = (engine.Diagnostic(engine.Reason.IMMUTABLE, ("mapping", "m1")),)
    for changed in (replace(off_window, contract="foreign-contract"),
                    replace(off_window, mapping=replace(mapping, provider_listing="other"))):
        for order in permutations((coverage, changed)):
            assert reasons(replace(value, observations=order), engine.Reason.IMMUTABLE) == expected
    if not relevant:
        baseline = good(replace(value, observations=(coverage,)))
        assert good(replace(value, observations=(coverage, off_window, off_window))) == baseline
        assert [item.observation for item in baseline.candidate.qualified] == ["positive"]


def test_immutable_mapping_binding_faults_accumulate_with_other_diagnostics():
    value = _july_input()
    mapping = value.mappings[0].mapping
    day, last = date(2025, 7, 2), date(2025, 7, 5)
    event = Action("anc", "1", last, ActionKind.SPLIT, Decimal(1), Decimal(2))
    row = evidence("ancillary", mapping=mapping, span=Interval(last, last), events=(event,),
                   observed=value.scope.clock, superseded=True)
    malformed = replace(row, observation="bad", events=(replace(event, after=Decimal(3)),),
                        observed=row.observed.astimezone(timezone(timedelta(hours=1))))
    other = replace(mapping, version="m2")
    missing_binding = replace(row, mapping=other)
    disagreeing = replace(missing_binding, observation="other", events=(), contract="another-contract")
    bridge, = with_bridge((SPLIT,)).bridges
    bad_bridge = replace(bridge, day=None)
    rows = (row, malformed, replace(row, observation="foreign", events=(), contract="foreign-contract"),
            missing_binding, disagreeing)
    expected = (
        engine.Diagnostic(engine.Reason.IMMUTABLE, ("event", "m1", "anc", "1")),
        engine.Diagnostic(engine.Reason.IMMUTABLE, ("mapping", "m1")),
        engine.Diagnostic(engine.Reason.IMMUTABLE, ("mapping", "m2")),
        engine.Diagnostic(engine.Reason.MALFORMED, ("observation", "m1", "bad")),
        engine.Diagnostic(engine.Reason.BRIDGE, ("ambiguous bridge event",)),
        engine.Diagnostic(engine.Reason.BRIDGE, ("bridge binding",)),
    )
    for order in permutations(rows):
        for bridges in ((bad_bridge, bridge, bridge), (bridge, bridge, bad_bridge)):
            assert reasons(replace(value, observations=order, bridges=bridges), engine.Reason.IMMUTABLE,
                           engine.Reason.MALFORMED, engine.Reason.BRIDGE) == expected


def test_immutable_mapping_binding_at_membership_limit(monkeypatch):
    outside = Interval(NEXT, NEXT)
    events = tuple(replace(SPLIT, event=f"ancillary-{index}", day=NEXT) for index in range(8))
    row = evidence("outside", span=outside, events=events, superseded=True)
    coverage = evidence("positive", events=events, completeness=Completeness.EVENT_FREE)
    observations = (coverage,) + (row,) * (engine.MAX_OBSERVATIONS - 1)
    assert len(observations) == engine.MAX_OBSERVATIONS
    assert sum(len(item.events) for item in observations) == engine.MAX_MEMBERSHIPS
    assert good(source(*observations)).candidate.members == ()
    conflicting = replace(row, observation="foreign", contract="foreign-contract",
                          events=tuple(replace(event, event=f"foreign-{event.event}") for event in events))
    rows = (*observations[:-1], conflicting)
    expected = (engine.Diagnostic(engine.Reason.IMMUTABLE, ("mapping", "1")),)
    for order in (rows, tuple(reversed(rows))):
        assert reasons(source(*order), engine.Reason.IMMUTABLE) == expected

    def unexpected(*args):
        pytest.fail("immutable validation exceeded the membership budget")

    monkeypatch.setattr(engine, "_immutable_observations", unexpected)
    overflow = replace(conflicting, events=(*conflicting.events, replace(events[-1], event="extra")))
    assert reasons(source(*rows[:-1], overflow), engine.Reason.LIMIT) == (
        engine.Diagnostic(engine.Reason.LIMIT, ("event memberships",)),
    )
