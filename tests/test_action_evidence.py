from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from riskengine.db.action_evidence import (
    Action, ActionKind, Completeness, EventScope, Evidence, FixturePolicy, IdentityState, Interval,
    Listing, Mapping, Origin, admit_fixture, admit_production, exposure_after, normalize_actions,
    validate_mappings,
)


def day(number):
    return date(2024, 1, number)


NOW = datetime(2024, 2, 1, tzinfo=timezone.utc)
LISTING = Listing(1, "class-A", "listing-A", "XNAS", "USD", "common_stock")
MAPPING = Mapping(LISTING, "fixture", "p1", "ABC", "v1", Interval(day(1), day(31)),
                  IdentityState.VERIFIED, True)
POLICY = FixturePolicy("fixture", "daily-complete", timedelta(days=2))


def segment(start=1, end=31, **changes):
    return replace(Evidence(f"fixture-{start}-{end}", MAPPING, POLICY.contract, Interval(day(start), day(end)),
                            NOW, day(end), Completeness.EVENT_FREE, Origin.SYNTHETIC, "fixture-closure"),
                   **changes)


def admit(span, *evidence, mappings=(MAPPING,)):
    return admit_fixture(span, LISTING, mappings, evidence, now=NOW, policy=POLICY)


def split(event="split", version="v1", when=5, before="1", after="2", replaces=None):
    return Action(event, version, day(when), ActionKind.SPLIT, Decimal(before), Decimal(after), replaces)


def test_empty_interval_and_production_isolation():
    assert exposure_after(day(1), day(1)) is None
    assert exposure_after(day(1), day(2)) == Interval(day(2), day(2))
    assert admit(None).accepted
    span = Interval(day(1), day(2))
    for origin in Origin:
        candidate = segment(origin=origin)
        assert "production_admission_disabled" in admit_production((candidate,)).reasons
        assert admit(span, candidate).accepted == (origin is Origin.SYNTHETIC)
    assert not admit(span, segment(), segment(origin=Origin.LEGACY)).accepted
    assert not admit(None, mappings=(replace(MAPPING, listing_level=False),)).accepted
    assert not admit(None, mappings=(replace(MAPPING, state=IdentityState.DISPUTED),)).accepted
    assert not admit(None, mappings=(replace(MAPPING, state=IdentityState.UNVERIFIED),)).accepted


def test_validated_intervals_and_provenance():
    with pytest.raises(ValueError, match="invalid_interval"):
        Interval(NOW, day(1))
    with pytest.raises(ValueError, match="invalid_interval"):
        Interval(day(2), day(1))
    older = segment(2, 5, observed=NOW - timedelta(days=1))
    latest = segment(5, 8)
    span = Interval(day(2), day(8))
    assert admit(span, older, latest).contributors == (older, latest)
    assert admit(span, segment(2, 5), segment(6, 8)).accepted
    assert "coverage_gap" in admit(span, segment(2, 5), segment(7, 8)).reasons  # Saturday gap
    assert "coverage_gap" in admit(span, segment(3, 8)).reasons
    assert "coverage_gap" in admit(Interval(day(1), day(4)), segment(2, 4)).reasons  # holiday gap
    assert admit(Interval(day(2), day(2)), segment(2, 2)).accepted
    assert "stale_evidence" in admit(span, replace(older, observed=NOW-timedelta(days=3)), latest).reasons


@pytest.mark.parametrize(("change", "reason"), [
    ({"completeness": Completeness.UNKNOWN}, "unknown"),
    ({"completeness": Completeness.EVENTS_ONLY}, "events_only"),
    ({"completeness": Completeness.PARTIAL}, "partial"),
    ({"closure": None}, "closure_missing"),
    ({"final_through": day(2)}, "provisional_evidence"),
    ({"observed": NOW + timedelta(days=1)}, "stale_evidence"),
    ({"superseded": True}, "superseded"),
    ({"conflict": True}, "event_conflict"),
    ({"reconciliation": True}, "reconciliation_required"),
    ({"contract": "other"}, "scope_mismatch"),
    ({"events": (Action("merger", "v1", day(4), ActionKind.UNSUPPORTED),)}, "unsupported_action"),
])
def test_evidence_rejections(change, reason):
    assert reason in admit(Interval(day(1), day(5)), segment(**change)).reasons


def test_mapping_aliases_identity_and_continuity():
    left = replace(MAPPING, valid=Interval(day(1), day(5)))
    right = replace(MAPPING, version="v2", symbol="XYZ", valid=Interval(day(6), day(31)))
    span = Interval(day(1), day(9))
    evidence = (segment(1, 5, mapping=left), segment(6, 9, mapping=right))
    assert admit(span, *evidence, mappings=(left, right)).accepted
    moved = replace(right, provider_listing="different")
    assert "identity_continuity_unverified" in admit(
        span, evidence[0], replace(evidence[1], mapping=moved), mappings=(left, moved),
    ).reasons
    assert not admit(span, *evidence, mappings=(MAPPING,)).accepted
    transfer = replace(right, listing=replace(LISTING, mic="XNYS"), state=IdentityState.UNVERIFIED)
    assert not admit(span, evidence[0], replace(evidence[1], mapping=transfer), mappings=(left, transfer)).accepted
    reused = replace(right, provider_listing="p2", symbol="ABC",
                     listing=replace(LISTING, instrument=2, security="class-B", listing="listing-B"))
    validate_mappings((left, reused))
    with pytest.raises(ValueError, match="mapping_conflict"):
        validate_mappings((left, replace(reused, valid=left.valid)))
    validate_mappings((left, replace(reused, valid=left.valid, listing=replace(reused.listing, mic="XNYS"))))


@pytest.mark.parametrize(("before", "after", "reason"), [
    ("0", "2", "invalid_ratio"),
    ("1", "-2", "invalid_ratio"),
    ("NaN", "2", "invalid_ratio"),
    ("1", "Infinity", "invalid_ratio"),
    ("1e-350", "1e350", "unrepresentable_ratio"),
    ("1e350", "1e-350", "unrepresentable_ratio"),
    ("1", "1.00000000000000000000000001", "unrepresentable_ratio"),
    ("1", "1e-310", "unrepresentable_ratio"),
])
def test_ratio_boundaries(before, after, reason):
    with pytest.raises(ValueError, match=reason):
        split(before=before, after=after)


def test_event_idempotency_conflict_cancellation_and_revision():
    event = split()
    revision = split(version="v2", after="1.5", replaces=event.key)
    assert normalize_actions((event, event)) == (event,)
    assert normalize_actions((event, revision)) == (revision,)
    assert revision.after == Decimal("1.5")
    assert split(before="5", after="1").multiplier() == .2
    with pytest.raises(ValueError, match="event_conflict"):
        normalize_actions((event, replace(event, after=Decimal("3"))))
    with pytest.raises(ValueError, match="ambiguous_same_day_actions"):
        normalize_actions((event, split(event="other")))
    cancel = Action("split", "v3", day(5), ActionKind.CANCELLATION, replaces=revision.key)
    assert normalize_actions((event, revision, cancel)) == ()
    with pytest.raises(ValueError, match="event_conflict"):
        normalize_actions((event, cancel))
    with pytest.raises(ValueError, match="invalid_lineage"):
        Action("split", "v4", day(5), ActionKind.CANCELLATION)
    span = Interval(day(2), day(8))
    observed = segment(events=(event, revision), completeness=Completeness.WITH_EVENTS)
    assert admit(span, observed).actions == (revision.bind(EventScope.from_mapping(MAPPING, POLICY.contract)),)
    assert admit(span, observed, segment(4, 6)).reasons == ("event_conflict",)


def test_incomplete_observation_cannot_be_ignored_when_it_conflicts():
    span = Interval(day(2), day(8))
    assertion = segment(4, 6, events=(split(),), completeness=Completeness.EVENTS_ONLY)
    assert admit(span, segment(2, 8), assertion).reasons == ("event_conflict",)
    unsupported = segment(4, 6, events=(Action("merger", "v1", day(5), ActionKind.UNSUPPORTED),),
                          completeness=Completeness.PARTIAL)
    assert admit(span, segment(2, 8), unsupported).reasons == ("unsupported_action",)


def cancellation(target, version="cancel"):
    return Action(target.event, version, target.day, ActionKind.CANCELLATION, replaces=target.key)


def test_events_only_cancellation_remains_an_assertion_without_active_events():
    event = split()
    cancelled = cancellation(event)
    partial = segment(4, 6, events=(event, cancelled, cancelled), completeness=Completeness.EVENTS_ONLY)
    complete = segment(2, 8, events=(event,), completeness=Completeness.WITH_EVENTS)
    span = complete.covered
    refused = admit(span, complete, partial)
    assert refused.reasons == ("event_conflict",)
    assert any(chain[0].kind is ActionKind.CANCELLATION for chain in refused.assertions)
    empty = segment(2, 8, events=(event, cancelled))
    admitted = admit(span, empty, partial)
    assert admitted.accepted and admitted.actions == ()
    assert admitted.lineage == admitted.assertions and len(admitted.lineage) == 1
    assert admit(span, complete, replace(partial, events=())).accepted  # Omission carries no assertion.


@pytest.mark.parametrize("ratio", ["1.5", "2"])
@pytest.mark.parametrize("completeness", [Completeness.PARTIAL, Completeness.EVENTS_ONLY])
def test_incomplete_supersession_conflicts_even_without_financial_change(ratio, completeness):
    old = split()
    new = split(version="v2", after=ratio, replaces=old.key)
    complete = segment(2, 8, events=(old,), completeness=Completeness.WITH_EVENTS)
    partial = segment(4, 6, events=(old, new), completeness=completeness)
    assert admit(complete.covered, complete, partial).reasons == ("event_conflict",)
    resolved = admit(complete.covered, replace(complete, events=(old, new)), partial)
    assert resolved.accepted and resolved.actions[0].key == new.key


def test_provisional_and_contending_tombstones_cannot_authorize_old_coverage():
    event = split()
    cancelled = cancellation(event)
    closed = segment(2, 8, events=(event,), completeness=Completeness.WITH_EVENTS)
    provisional = segment(4, 6, events=(event, cancelled), final_through=day(4))
    assert admit(closed.covered, closed, provisional).reasons == ("event_conflict",)
    fork = replace(provisional, events=(event, cancelled, cancellation(event, "other")))
    assert admit(closed.covered, fork).reasons == ("event_conflict",)
    second = replace(provisional, observation="fork", events=(event, cancellation(event, "other")))
    assert admit(closed.covered, segment(2, 8), provisional, second).reasons == ("event_conflict",)


def test_cancellation_of_unrelated_events_does_not_invalidate_coverage():
    event, unrelated = split(), split(event="unrelated")
    other_listing = replace(LISTING, instrument=2, security="class-B", listing="listing-B")
    other_mapping = replace(MAPPING, listing=other_listing, provider_listing="p2", symbol="XYZ")
    complete = segment(2, 8, events=(event,), completeness=Completeness.WITH_EVENTS)
    partial = segment(4, 6, events=(unrelated, cancellation(unrelated)), completeness=Completeness.EVENTS_ONLY)
    other = replace(partial, observation="elsewhere", mapping=other_mapping, events=(event, cancellation(event)))
    admitted = admit(complete.covered, complete, partial, other, mappings=(MAPPING, other_mapping))
    assert admitted.accepted and len(admitted.assertions) == 2
    assert all(chain[0].scope.listing == LISTING for chain in admitted.assertions)


def test_scoped_lineage_cannot_cancel_or_supersede_across_namespaces():
    first = EventScope.from_mapping(MAPPING, POLICY.contract)
    second = replace(first, mapping_version="v2")
    base = split().bind(first)
    other = split(when=6).bind(second)
    assert normalize_actions((base, other)) == (base, other)
    for replacement in (cancellation(base), split(version="v3", replaces=base.key)):
        with pytest.raises(ValueError, match="event_conflict"):
            normalize_actions((base, replacement.bind(second)))
    malformed = segment(2, 8, events=(base, cancellation(base).bind(second)))
    assert admit(malformed.covered, malformed).reasons == ("event_scope_mismatch",)
