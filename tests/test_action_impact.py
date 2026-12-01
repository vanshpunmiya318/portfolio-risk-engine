from contextlib import closing
from dataclasses import fields, replace
import sqlite3

import pytest

from riskengine.db.action_evidence import Action, ActionKind, Completeness, EventScope, Interval
from riskengine.db.action_impact import (
    CashMovement, Execution, ImpactKind, PortfolioHistory, Scope, assess_fixture_trade, cash_at,
    compare_projections, evidence_revision, portfolio_revision, projection_revision, require_current_impact,
    require_current_scope,
)
from riskengine.db.schema.loader import schema_sql
from riskengine.db.transactions import get_cash_balance, get_cost_basis, get_positions, validate_transactions
from riskengine.risk.attribution import calculate_performance_attribution
from test_action_evidence import LISTING, MAPPING, NOW, POLICY, cancellation, day, segment, split


def trade(identity, on, shares, price, side="BUY", instrument=1):
    return Execution(identity, instrument, day(on), side, shares, price)


def history(*trades, deposit=1000, extra_cash=()):
    return PortfolioHistory(1, trades, (CashMovement(day(1), deposit), *extra_cash))


def assess(original, proposed, end, *coverage, projection=(), **options):
    options.setdefault("mappings", (MAPPING,))
    return assess_fixture_trade(original, proposed, day(end), listing=LISTING, evidence=coverage,
                                policy=POLICY, now=NOW, projection=projection, **options)


def bound(*actions):
    scope = EventScope.from_mapping(MAPPING, POLICY.contract)
    return tuple(action.bind(scope) for action in actions)


def test_same_day_flat_and_carried_split_requirements():
    action = split(when=5)
    first = assess(history(), trade(1, 5, 4, 100), 5, projection=(action,))
    assert first.eligible_under_fixture and first.requirements == () and first.proposed.position.shares == 4
    same_day = assess(history(trade(1, 5, 4, 100)), trade(2, 5, 4, 110, "SELL"), 5)
    assert same_day.requirements == () and same_day.eligible_under_fixture
    assert same_day.proposed.position.shares == 0
    carried = assess(history(trade(1, 4, 4, 100)), trade(2, 5, 7, 60, "SELL"), 5,
                     segment(5, 5, events=(action,), completeness=Completeness.WITH_EVENTS),
                     projection=bound(action))
    assert carried.eligible_under_fixture and carried.requirements == (Interval(day(5), day(5)),)
    assert carried.proposed.position.shares == 1
    units = assess(history(), replace(trade(1, 5, 4, 100), execution_units_confirmed=False), 5)
    assert "execution_units_unverified" in units.reasons
    no_cash = assess(history(deposit=10), trade(1, 5, 4, 100), 5)
    assert no_cash.requirements == () and "cash_deficit" in no_cash.reasons
    unsupported = Action("merger", "v1", day(5), ActionKind.UNSUPPORTED)
    blocked = assess(history(), trade(1, 5, 4, 100), 5, segment(
        events=(unsupported,), completeness=Completeness.EVENTS_ONLY,
    ))
    assert blocked.requirements == () and "unsupported_action" in blocked.reasons
    assert "reconciliation_required" in assess(
        history(), trade(1, 5, 4, 100), 5, segment(reconciliation=True),
    ).reasons


def test_flat_boundary_retains_proof_and_backdated_trade_reopens_gap():
    original = history(trade(1, 2, 4, 20), trade(2, 5, 4, 22, "SELL"))
    proof = segment(3, 5)
    reopen = assess(original, trade(3, 20, 2, 20), 20, proof)
    assert reopen.eligible_under_fixture and reopen.requirements == ()
    assert reopen.history_requirements == (Interval(day(3), day(5)),)
    assert "coverage_gap" in assess(original, trade(3, 20, 2, 20), 20).reasons
    backdated = assess(original, trade(3, 4, 2, 20), 20, proof)
    assert backdated.requirements == (Interval(day(3), day(20)),)
    assert "coverage_gap" in backdated.reasons


def test_backdated_sale_keeps_original_branch_and_later_cash_is_validated():
    original = history(trade(1, 2, 4, 20), trade(2, 10, 4, 25, "SELL"))
    result = assess(original, trade(3, 5, 4, 22, "SELL"), 5, segment())
    assert result.cutoff == day(10)
    assert result.requirements == (Interval(day(3), day(10)),)
    assert "negative_position" in result.reasons
    portfolio = history(trade(2, 12, 9, 100, instrument=2), deposit=1000)
    acquisition = assess(portfolio, trade(1, 5, 2, 100), 5)
    assert acquisition.requirements == () and "cash_deficit" in acquisition.reasons


def test_replay_rejects_overflow_and_unrepresentable_execution_notional():
    for shares, price in ((1e300, 1e300), (1e-300, 1e-300)):
        result = assess(history(), trade(1, 5, shares, price), 5)
        assert "nonfinite_accounting" in result.reasons
    first = split(when=5, after="1e300")
    second = split(event="second", when=6, after="1e10")
    result = compare_projections(1, (history(trade(1, 2, 1, 10)),), (), (first, second), day(10))
    assert result.kind is ImpactKind.INVALID_HISTORY
    assert result.portfolios[0][2].issue == "nonfinite_accounting"


@pytest.mark.parametrize(("trades", "actions", "expected"), [
    ((trade(1, 2, 5, 100),), (), (500, 5, 500, 100, 0)),
    ((trade(1, 2, 5, 100), trade(2, 3, 5, 80), trade(3, 4, 4, 120, "SELL")),
     (), (580, 6, 540, 90, 120)),
    ((trade(1, 2, 4, 100), trade(2, 6, 2, 60), trade(3, 7, 3, 70, "SELL")),
     (split(),), (690, 7, 364, 52, 54)),
])
def test_reference_engine_accounting(trades, actions, expected):
    ledger = history(*trades)
    coverage = segment(events=actions, completeness=Completeness.WITH_EVENTS if actions else Completeness.EVENT_FREE)
    assessment = assess(history(*trades[:-1]), trades[-1], 8, coverage, projection=bound(*actions))
    assert assessment.eligible_under_fixture
    position = assessment.proposed.position
    assert (cash_at(ledger, day(8)), position.shares, position.basis, position.average, position.realized) == expected
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(schema_sql())
        db.execute("INSERT INTO portfolios VALUES (1, 'Fixture', 'USD')")
        db.execute("INSERT INTO instruments(id,ticker,name,asset_type,currency) VALUES (1,'A','A','Equity','USD')")
        db.execute("INSERT INTO cash_flows VALUES (1,1,'2024-01-01','DEPOSIT',1000,'USD','test')")
        db.executemany("INSERT INTO transactions VALUES (?,1,1,?,?,?,?,'USD','test')",
                       [(t.identity, t.day.isoformat(), t.side, t.quantity, t.price) for t in trades])
        db.executemany(
            "INSERT INTO corporate_actions(instrument_id,ex_date,action_type,ratio,source,fetched_at) VALUES (1,?,'SPLIT',?,'test','test')",
            [(a.day.isoformat(), a.multiplier()) for a in actions],
        )
        assert validate_transactions(db, 1, "2024-01-08")
        basis = get_cost_basis(db, 1, "2024-01-08").iloc[0]
        held = get_positions(db, 1, "2024-01-08").iloc[0]
        assert (get_cash_balance(db, 1, "2024-01-08"), held["quantity"], basis["total_cost"],
                basis["average_cost"]) == expected[:4]
        # The attribution API requires a closing price even for its realized result.
        with pytest.raises(ValueError, match="Missing closing price"):
            calculate_performance_attribution(db, 1, "2024-01-08")
        db.execute("INSERT INTO prices VALUES (1,1,'2024-01-08',100,100,100,100,100,1,'test','test')")
        assert calculate_performance_attribution(db, 1, "2024-01-08").iloc[0]["realized_gain_usd"] == expected[4]


def test_reverse_multiple_splits_and_fractional_delivery():
    first = split(when=3)
    second = split(event="reverse", when=6, before="5", after="1")
    ledger = history(trade(1, 2, 10, 10), trade(2, 4, 5, 10))
    result = compare_projections(1, (ledger,), (), (first, second), day(10))
    assert result.portfolios[0][2].position.shares == 5
    assert result.portfolios[0][2].position.basis == 150
    odd = history(trade(1, 2, 7, 10))
    assert compare_projections(1, (odd,), (), (second,), day(10)).kind is ImpactKind.INVALID_HISTORY
    allowed = compare_projections(1, (odd,), (), (second,), day(10), fractional_deliverable=True)
    assert allowed.portfolios[0][2].position.shares == pytest.approx(1.4)


def test_invalid_correction_and_valid_correction_require_separate_review():
    ledger = history(trade(1, 2, 10, 10), trade(2, 6, 18, 12, "SELL"))
    original = split()
    candidate = split(version="v2", after="1.5", replaces=original.key)
    result = compare_projections(1, (ledger,), (original,), (candidate,), day(8), cutoffs=(day(5),))
    assert result.kind is ImpactKind.INVALID_HISTORY and result.blocks_dependents
    assert result.supplied_histories_valid is False and not result.activation_authorized
    assert result.read_policy == "last_accepted_with_warning"
    assert result.candidate == (candidate,) and result.accepted == (original,)
    _, before, after = result.portfolios[0]
    assert before.position.shares == 2
    assert after.attempted_shares == -3 and after.issue == "negative_position"
    assert ledger.executions[-1].quantity == 18
    valid = compare_projections(1, (ledger,), (original,), (split(
        version="v3", after="2.5", replaces=original.key),), day(8))
    assert valid.kind is ImpactKind.REVIEW_REQUIRED and valid.supplied_histories_valid
    assert not valid.activation_authorized
    assert valid.portfolios[0][2].position.shares == 7
    assert compare_projections(1, (ledger,), (original,), (original,), day(8)).kind is ImpactKind.NO_ACCOUNTING_CHANGE
    assert compare_projections(1, (ledger,), (original,), (), day(8)).kind is ImpactKind.NO_ACCOUNTING_CHANGE
    cancel = Action(original.event, "v4", day(5), ActionKind.CANCELLATION, replaces=original.key)
    assert compare_projections(1, (ledger,), (original,), (cancel,), day(8)).kind is ImpactKind.INVALID_HISTORY
    assert compare_projections(1, (ledger,), (original,), (), day(8), mapping_compatible=False).kind is ImpactKind.CONFLICT
    changed_date = split(version="v5", when=8, replaces=original.key)
    assert compare_projections(1, (ledger,), (original,), (changed_date,), day(8)).kind is ImpactKind.INVALID_HISTORY
    unsupported = Action(original.event, "v6", day(5), ActionKind.UNSUPPORTED, replaces=original.key)
    assert compare_projections(1, (ledger,), (original,), (unsupported,), day(8)).kind is ImpactKind.UNSUPPORTED
    assert compare_projections(1, (ledger,), (original,), (split(event="future", when=20),),
                               day(8)).kind is ImpactKind.NO_ACCOUNTING_CHANGE


SCOPE = Scope("db", "epoch", "file", 1, "mapping", "evidence", "projection", "ledger", "candidate")


@pytest.mark.parametrize("field", [field.name for field in fields(SCOPE)])
def test_scope_rejects_every_stale_component(field):
    require_current_scope(SCOPE, SCOPE)
    with pytest.raises(ValueError, match="stale_scope"):
        require_current_scope(SCOPE, replace(SCOPE, **{field: 2 if field == "instrument" else "changed"}))


def test_evidence_projection_and_scoped_portfolio_revisions():
    event = split()
    original = projection_revision(SCOPE, (event,))
    assert original == projection_revision(SCOPE, (event, event))
    assert original == projection_revision(replace(SCOPE, evidence="later"), (event,))
    assert evidence_revision(SCOPE, ("a",)) == evidence_revision(SCOPE, ("a", "a"))
    assert evidence_revision(SCOPE, ("a",)) != evidence_revision(replace(SCOPE, evidence="later"), ("a",))
    assert original != projection_revision(SCOPE, (split(after="3"),))
    assert original != projection_revision(replace(SCOPE, epoch="restored"), (event,))
    assert original != projection_revision(replace(SCOPE, database="adopted"), (event,))
    assert portfolio_revision("db", "epoch", 1, "cash", "ledger", (1,), {1: original, 2: "a"}) == (
        portfolio_revision("db", "epoch", 1, "cash", "ledger", (1,), {1: original, 2: "b"})
    )


def test_events_only_cancellation_blocks_eligibility_without_replacing_accepted_arithmetic():
    event = split()
    complete = segment(events=(event,), completeness=Completeness.WITH_EVENTS)
    cancelled = segment(4, 6, events=(event, cancellation(event)), completeness=Completeness.EVENTS_ONLY)
    result = assess(history(trade(1, 2, 10, 10)), trade(2, 6, 1, 10), 8, complete, cancelled,
                    projection=bound(event))
    assert not result.eligible_under_fixture and result.reasons == ("event_conflict",)
    assert result.proposed.position.shares == 21


@pytest.mark.parametrize("change", ["bare", "event", "version", "exact_ratio", "instrument", "provider",
                                    "listing", "security", "mapping_version", "contract"])
def test_projection_must_match_canonical_scoped_versions(change):
    original, proposed = history(trade(1, 2, 10, 10)), trade(2, 6, 1, 10)
    event = split()
    exact, = bound(event)
    scope = exact.scope
    if change in ("bare", "event", "version", "exact_ratio"):
        different = {
            "bare": event,
            "event": replace(exact, event="foreign"),
            "version": replace(exact, version="other"),
            "exact_ratio": split(after="2.00000000000000000000000000001").bind(scope),
        }[change]
    elif change in ("instrument", "listing", "security"):
        listing = replace(scope.listing, **{change: 2 if change == "instrument" else "foreign"})
        different = replace(exact, scope=replace(scope, listing=listing))
    else:
        different = replace(exact, scope=replace(scope, **{change: "foreign"}))
    assert different.multiplier() == exact.multiplier()
    complete = segment(events=(event,), completeness=Completeness.WITH_EVENTS)
    replay = assess(original, proposed, 8, complete, projection=(exact, exact))
    assert replay.eligible_under_fixture
    rejected = assess(original, proposed, 8, complete, projection=(different,))
    assert rejected.reasons == ("projection_evidence_mismatch",)
    assert rejected.proposed.position == replay.proposed.position
    assert projection_revision(SCOPE, (different,)) == projection_revision(SCOPE, (exact,))


def test_projection_cannot_omit_or_reintroduce_scoped_event_lineage():
    original, proposed = history(trade(1, 2, 10, 10)), trade(2, 6, 1, 10)
    event = split()
    revised = split(version="v2", replaces=event.key)
    cancelled = cancellation(event)
    for events, level, projection in (
        ((event,), Completeness.WITH_EVENTS, ()),
        ((), Completeness.EVENT_FREE, bound(event)),
        ((event, revised), Completeness.WITH_EVENTS, bound(event)),
        ((event, cancelled), Completeness.EVENT_FREE, bound(event)),
        ((event, cancelled), Completeness.EVENT_FREE, ()),
    ):
        result = assess(original, proposed, 8, segment(events=events, completeness=level),
                        projection=projection)
        assert result.reasons == ("projection_evidence_mismatch",)
    assert assess(original, proposed, 8, segment(events=(event, cancelled)),
                  projection=bound(event, cancelled)).eligible_under_fixture


@pytest.mark.parametrize("dust_side", ["BUY", "SELL"])
def test_rounding_in_share_addition_or_subtraction_cannot_exclude_split_gap(dust_side):
    residual = 2**-55
    original = history(trade(1, 2, 1, 1), trade(2, 3, residual, 1, dust_side),
                       trade(3, 5, 1, 1, "SELL"))
    scale = split(event="gap-split", when=6, after=str(2**55))
    result = assess(original, trade(4, 8, 1, 1), 8, segment(3, 5), projection=bound(scale))
    assert not result.eligible_under_fixture and "coverage_gap" in result.reasons
    assert result.original.rounded_flat and result.proposed.rounded_flat
    assert result.requirements == (Interval(day(3), day(8)),)
    assert result.proposed.position.shares == 1  # Binary64 accounting is unchanged.


def test_convergence_does_not_use_identical_rounded_positions_to_drop_later_coverage():
    original = history(trade(1, 2, 1, 1), trade(3, 5, 1, 1, "SELL"), trade(4, 10, 1, 1))
    result = assess(original, trade(2, 3, 2**-55, 1), 5, segment(3, 5))
    assert result.cutoff == day(10)
    assert result.requirements == (Interval(day(3), day(10)),)
    assert result.reasons == ("coverage_gap",)


def test_exact_liquidation_closes_exposure_but_the_other_branch_can_remain_open():
    original = history(trade(1, 2, 2, 1), trade(3, 5, 2, 1, "SELL"))
    reopened = assess(original, trade(4, 8, 1, 1), 8, segment(3, 5))
    assert reopened.eligible_under_fixture and not reopened.original.rounded_flat
    assert reopened.history_requirements == (Interval(day(3), day(5)),)
    assert not reopened.requirements
    added = assess(original, trade(2, 3, 1, 1), 8, segment(3, 8))
    assert added.eligible_under_fixture
    assert added.original.position.shares == 0 and added.proposed.position.shares == 1
    assert added.requirements == (Interval(day(3), day(8)),)
    sold = assess(history(trade(1, 2, 2, 1)), trade(3, 5, 2, 1, "SELL"), 8, segment(3, 8))
    assert sold.eligible_under_fixture
    assert sold.original.position.shares == 2 and sold.proposed.position.shares == 0
    assert sold.requirements == (Interval(day(3), day(8)),)


def test_reverse_splits_and_exact_proof_budget_fail_closed():
    original = history(trade(1, 2, 1, 1))
    tiny = split(event="tiny", when=4, after="1e-300")
    another = replace(tiny, event="underflow", day=day(5))
    small = compare_projections(1, (original,), (), (tiny,), day(8), fractional_deliverable=True)
    assert small.portfolios[0][2].position.shares == 1e-300
    underflow = compare_projections(1, (original,), (), (tiny, another), day(8),
                                    fractional_deliverable=True)
    assert underflow.kind is ImpactKind.INVALID_HISTORY
    assert underflow.portfolios[0][2].issue == "nonfinite_accounting"
    denominator = 10**120 + 1
    repeated = tuple(split(event=f"split-{n}", when=n, before=str(denominator),
                           after=str(denominator + denominator // 2)) for n in range(3, 16))
    result = assess(original, trade(2, 18, 1, 1), 18,
                    segment(events=repeated, completeness=Completeness.WITH_EVENTS),
                    projection=bound(*repeated), fractional_deliverable=True)
    assert not result.eligible_under_fixture and "share_proof_indeterminate" in result.reasons
    assert result.original.position.shares > 0


def test_historical_acquisition_binds_the_continuously_held_provider_listing():
    a = replace(MAPPING, valid=Interval(day(1), day(5)))
    alias = replace(MAPPING, version="v2", symbol="XYZ", valid=Interval(day(6), day(31)))
    changed = replace(alias, provider_listing="unverified-new-key")
    original, proposed = history(trade(1, 5, 4, 10)), trade(2, 7, 1, 10)
    for successor, expected in ((alias, ()), (changed, ("identity_continuity_unverified",))):
        evidence = segment(6, 8, mapping=successor)
        assert assess(original, proposed, 8, evidence, mappings=(a, successor)).reasons == expected
        assert assess(history(proposed), original.executions[0], 8, evidence,
                      mappings=(a, successor)).reasons == expected
    for identity in (replace(LISTING, security="other"), replace(LISTING, mic="XNYS")):
        successor = replace(alias, listing=identity)
        assert not assess(original, proposed, 8, segment(6, 8, mapping=successor),
                          mappings=(a, successor)).eligible_under_fixture
    closed = history(trade(1, 4, 4, 10), trade(2, 5, 4, 10, "SELL"))
    separate = assess(closed, trade(3, 7, 1, 10), 8, segment(5, 5, mapping=a),
                      segment(8, 8, mapping=changed), mappings=(a, changed))
    assert separate.eligible_under_fixture  # No exposure through the listing-key change.
    unrelated = replace(changed, listing=replace(LISTING, instrument=2), symbol="OUT",
                        valid=Interval(day(20), day(25)))
    assert assess(original, proposed, 8, segment(6, 8, mapping=alias),
                  mappings=(a, alias, unrelated, replace(unrelated, version="fork"))).eligible_under_fixture


@pytest.mark.parametrize("reason", ["unsupported_action", "reconciliation_required"])
def test_historical_acquisition_checks_boundary_blockers_without_requiring_a_split_segment(reason):
    event = Action("merger", "v1", day(2), ActionKind.UNSUPPORTED)
    boundary = (segment(2, 2, events=(event,), completeness=Completeness.EVENTS_ONLY)
                if reason == "unsupported_action" else segment(2, 2, reconciliation=True))
    result = assess(history(trade(1, 2, 10, 10)), trade(2, 6, 1, 10), 8, boundary, segment(3, 8))
    assert result.reasons == (reason,)
    assert result.requirements == (Interval(day(3), day(8)),)


def test_impact_scope_and_candidate_fingerprint_cannot_grant_activation():
    initial, = bound(split())
    candidate, = bound(split(version="v2", after="1.5", replaces=initial.key))
    good = history(trade(1, 2, 10, 10))
    omitted = replace(history(trade(1, 2, 10, 10), trade(2, 6, 18, 12, "SELL")), portfolio=2)

    def impact(histories, event=candidate):
        return compare_projections(1, histories, (initial,), (event,), day(8))

    empty, partial, invalid = impact(()), impact((good,)), impact((good, omitted))
    assert all(a.supplied_assessment_completed and a.impact_completeness == "unknown"
               and not a.activation_authorized for a in (empty, partial, invalid))
    assert empty.assessed_portfolios == () and empty.supplied_histories_valid is None
    assert partial.assessed_portfolios == (1,) and partial.supplied_histories_valid
    assert invalid.assessed_portfolios == (1, 2) and invalid.supplied_histories_valid is False
    assert invalid.portfolios[-1][2].attempted_shares == -3
    assert impact((omitted, good)).assessment_revision == invalid.assessment_revision
    require_current_impact(partial, impact((good,)), SCOPE, SCOPE)
    for changed in (empty, invalid, impact((good,), replace(candidate, version="v3")),
                    impact((replace(good, executions=(trade(1, 2, 11, 10),)),))):
        with pytest.raises(ValueError, match="stale_impact"):
            require_current_impact(partial, changed, SCOPE, SCOPE)
    for key in ("database", "epoch", "mapping", "evidence", "ledger", "candidate"):
        with pytest.raises(ValueError, match="stale_scope"):
            require_current_impact(partial, partial, SCOPE, replace(SCOPE, **{key: "changed"}))


@pytest.mark.parametrize("reverse", [False, True])
def test_equal_binary64_split_correction_changes_required_exposure(reverse):
    exact, = bound(split(after="2"))
    residual, = bound(split(after="2.0000000000000000000000000001"))
    old, new = (residual, exact) if reverse else (exact, residual)
    new = replace(new, version="v2", replaces=old.key)
    ledger = history(trade(1, 2, 1, 10), trade(2, 6, 2, 10, "SELL"))
    assert old.multiplier() == new.multiplier() == 2.0

    result = compare_projections(1, (ledger,), (old,), (new,), day(8), fractional_deliverable=True)

    _, before, after = result.portfolios[0]
    assert before.position == after.position
    assert before.position.shares == before.position.basis == 0
    ends = (8, 6) if reverse else (6, 8)
    assert before.exposure == (Interval(day(3), day(ends[0])),)
    assert after.exposure == (Interval(day(3), day(ends[1])),)
    assert (before.rounded_flat, after.rounded_flat) == (reverse, not reverse)
    assert result.kind is ImpactKind.REVIEW_REQUIRED
    assert result.financially_equivalent is True and result.exposure_changed_portfolios == (1,)
    assert result.blocks_dependents and result.read_policy == "last_accepted_with_warning"
    assert not result.activation_authorized and result.accepted == (old,)
    assert ledger.executions[-1].quantity == 2


def test_historical_exposure_change_blocks_across_supplied_portfolios():
    old, new = bound(split(), split(version="v2", after="2.0000000000000000000000000001",
                                 replaces=("split", "v1")))
    reopened = history(trade(1, 2, 1, 10), trade(2, 6, 2, 10, "SELL"), trade(3, 9, 1, 20))
    unchanged = replace(history(trade(1, 2, 1, 10)), portfolio=2)

    result = compare_projections(1, (unchanged, reopened), (old,), (new,), day(10),
                                 cutoffs=(day(7), day(9)), fractional_deliverable=True)

    portfolio, before, after = result.portfolios[0]
    assert portfolio == 1 and before.position == after.position
    assert before.exposure == (Interval(day(3), day(6)), Interval(day(10), day(10)))
    assert after.exposure == (Interval(day(3), day(10)),)
    assert result.assessed_portfolios == (1, 2) and result.exposure_changed_portfolios == (1,)
    assert result.financially_equivalent is True
    assert result.kind is ImpactKind.REVIEW_REQUIRED and result.blocks_dependents


def test_equivalent_replay_and_evidence_refresh_do_not_require_impact_review():
    event, = bound(split())
    version, = bound(split(version="v2", replaces=event.key))
    ledger = history(trade(1, 2, 1, 10), trade(2, 6, 2, 10, "SELL"))
    replay = compare_projections(1, (ledger,), (event,), (event,), day(8))
    refresh = compare_projections(1, (ledger,), (event,), (version,), day(8))

    assert replay.assessment_revision != refresh.assessment_revision
    assert evidence_revision(SCOPE, ("original",)) != evidence_revision(SCOPE, ("refresh",))
    for result in (replay, refresh):
        assert result.kind is ImpactKind.NO_ACCOUNTING_CHANGE
        assert result.financially_equivalent is True and not result.exposure_changed_portfolios
        assert not result.portfolios and not result.blocks_dependents
        assert result.read_policy == "accepted" and not result.activation_authorized
