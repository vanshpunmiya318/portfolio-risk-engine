"""Isolated accounting comparisons and scope fencing for corporate-action evidence."""

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
import hashlib
import json
import math

from riskengine.db.action_evidence import (
    Action, Interval, admit_fixture, event_chains, exposure_after, normalize_actions, relevant_chains,
)
from riskengine.db.transactions import fold_cash_events


def _positive(value):
    return type(value) in (int, float) and 0 < value <= float.fromhex("0x1.fffffffffffffp+1023")


@dataclass(frozen=True)
class Execution:
    identity: int
    instrument: int
    day: date
    side: str
    quantity: float
    price: float
    execution_units_confirmed: bool = True

    def __post_init__(self):
        if (type(self.day) is not date or self.side not in {"BUY", "SELL"}
                or any(type(n) is not int or n <= 0 for n in (self.identity, self.instrument))
                or not _positive(self.quantity) or not _positive(self.price)
                or type(self.execution_units_confirmed) is not bool):
            raise ValueError("invalid_execution")


@dataclass(frozen=True)
class CashMovement:
    day: date
    amount: float

    def __post_init__(self):
        if type(self.day) is not date or type(self.amount) not in (int, float) or not _positive(abs(self.amount)):
            raise ValueError("invalid_cash_movement")


@dataclass(frozen=True)
class PortfolioHistory:
    portfolio: int
    executions: tuple[Execution, ...]
    cash: tuple[CashMovement, ...]

    def __post_init__(self):
        if (type(self.portfolio) is not int or self.portfolio <= 0
                or type(self.executions) is not tuple or any(type(x) is not Execution for x in self.executions)
                or len({e.identity for e in self.executions}) != len(self.executions)
                or type(self.cash) is not tuple or any(type(c) is not CashMovement for c in self.cash)):
            raise ValueError("invalid_history")


@dataclass(frozen=True)
class Position:
    shares: float = 0.0
    basis: float = 0.0
    released: float = 0.0
    realized: float = 0.0

    @property
    def average(self):
        return self.basis / self.shares if self.shares > 0 else 0.0


@dataclass(frozen=True)
class Replay:
    position: Position
    timeline: tuple[tuple[date, int, Position], ...]
    exposure: tuple[Interval, ...]
    issue: str | None = None
    issue_day: date | None = None
    attempted_shares: float | None = None
    rounded_flat: bool = False
    episodes: tuple[Interval, ...] = ()
    flat_changes: tuple[tuple[date, bool], ...] = ()


_PROOF_BITS = 4096


def _proof_fits(shares: Fraction) -> bool:
    return max(shares.numerator.bit_length(), shares.denominator.bit_length()) <= _PROOF_BITS


def _replay(history, instrument, actions, cutoff, cutoffs=(), *, fractional_deliverable):
    """Sweep event boundaries only. A rounded-to-zero balance is not an anchor."""
    by_day = defaultdict(list)
    for trade in history.executions:
        if trade.instrument == instrument and trade.day <= cutoff:
            by_day[trade.day].append(trade)
    splits = {a.day: a for a in actions if a.day <= cutoff}
    position = Position()
    open_since = None
    intervals, episodes, timeline, flat_changes = [], [], [], []
    issue = issue_day = attempted_shares = None
    rounded_flat = False
    proof = Fraction(0)
    was_flat = True
    for day in sorted(set(by_day) | set(splits) | set(cutoffs) | {cutoff}):
        if day in splits:
            shares = position.shares * splits[day].multiplier()
            proof *= splits[day].ratio()
            if (not math.isfinite(shares) or position.shares and
                    abs(shares) < float.fromhex("0x1p-1022")):
                issue, issue_day = "nonfinite_accounting", day
                break
            if not _proof_fits(proof):
                issue, issue_day = "share_proof_indeterminate", day
                break
            if shares and not fractional_deliverable and not shares.is_integer():
                issue, issue_day = "unsupported_fractional_entitlement", day
                break
            position = Position(shares, position.basis, position.released, position.realized)
            timeline.append((day, 0, position))
        for trade in sorted(by_day[day], key=lambda row: row.identity):
            if not trade.execution_units_confirmed:
                issue, issue_day = "execution_units_unverified", day
                break
            shares, basis, released, realized = (position.shares, position.basis,
                                                 position.released, position.realized)
            notional = trade.quantity * trade.price
            if not _positive(notional):
                issue, issue_day = "nonfinite_accounting", day
                break
            if trade.side == "BUY":
                shares += trade.quantity
                basis += notional
                proof += Fraction(float(trade.quantity))
            else:
                shares -= trade.quantity
                if position.shares <= 0 or shares < -1e-9:
                    issue, issue_day = "negative_position", day
                    attempted_shares = shares
                    break
                sold_cost = trade.quantity * position.average
                basis -= sold_cost
                released += sold_cost
                realized += notional - sold_cost
                proof -= Fraction(float(trade.quantity))
            if not all(map(math.isfinite, (shares, basis, released, realized))):
                issue, issue_day = "nonfinite_accounting", day
                break
            if not _proof_fits(proof):
                issue, issue_day = "share_proof_indeterminate", day
                break
            if trade.side == "SELL" and abs(shares) < 1e-9:
                rounded_flat |= proof != 0
                shares = basis = 0.0
            proven_flat = proof == 0 and shares == 0 and basis == 0
            position = Position(shares, basis, released, realized)
            timeline.append((day, trade.identity, position))
            if proven_flat and open_since is not None:
                episodes.append(Interval(open_since, day))
                span = exposure_after(open_since, day)
                if span is not None:
                    intervals.append(span)
                open_since = None
            elif not proven_flat and open_since is None:
                open_since = day
        if issue:
            break
        if (open_since is None) != was_flat:
            was_flat = not was_flat
            flat_changes.append((day, was_flat))
        if day in cutoffs:
            timeline.append((day, -1, position))
    if open_since is not None:
        episodes.append(Interval(open_since, cutoff))
        span = exposure_after(open_since, cutoff)
        if span is not None:
            intervals.append(span)
    return Replay(position, tuple(timeline), tuple(intervals), issue, issue_day, attempted_shares,
                  rounded_flat, tuple(episodes), tuple(flat_changes))


def _cash(history: PortfolioHistory):
    events = defaultdict(float)
    for movement in history.cash:
        events[movement.day] += movement.amount
    for trade in history.executions:
        events[trade.day] += trade.quantity * trade.price * (1 if trade.side == "SELL" else -1)
    return fold_cash_events(sorted(events.items()), require_finite=True)


def cash_at(history: PortfolioHistory, cutoff: date) -> float:
    """Return cash at cutoff after validating the complete date-netted cash ledger."""
    return next((balance for day, (_, balance) in reversed(_cash(history).items()) if day <= cutoff), 0.0)


def _interval_union(intervals):
    result = []
    for span in sorted(set(intervals)):
        if result and span.start.toordinal() <= result[-1].end.toordinal() + 1:
            previous = result[-1]
            result[-1] = Interval(previous.start, max(previous.end, span.end))
        else:
            result.append(span)
    return tuple(result)


def _convergence(before: Replay, after: Replay, cutoff: date, horizon: date) -> date:
    left, right = dict(before.flat_changes), dict(after.flat_changes)
    old = new = True
    for day in sorted(left.keys() | right.keys() | {cutoff}):
        if any(failure is not None and failure <= day for failure in (before.issue_day, after.issue_day)):
            break
        old, new = left.get(day, old), right.get(day, new)
        if day >= cutoff and old and new:
            return day
    return horizon


@dataclass(frozen=True)
class TradeAssessment:
    cutoff: date
    requirements: tuple[Interval, ...]
    history_requirements: tuple[Interval, ...]
    original: Replay
    proposed: Replay
    reasons: tuple[str, ...]

    @property
    def eligible_under_fixture(self):
        return not self.reasons


def assess_fixture_trade(history: PortfolioHistory, proposed: Execution, cutoff: date, *,
                         listing, mappings, evidence, policy, now,
                         projection: tuple[Action, ...] = (), fractional_deliverable=False) -> TradeAssessment:
    """Assess an insertion from complete ledger origin, with no unverified checkpoint input."""
    if type(cutoff) is not date or cutoff < proposed.day or listing.instrument != proposed.instrument:
        raise ValueError("invalid_trade_scope")
    candidate = PortfolioHistory(history.portfolio, (*history.executions, proposed), history.cash)
    horizon = max([cutoff, *(t.day for t in history.executions if t.instrument == proposed.instrument)])
    actions = normalize_actions(projection, through=horizon)
    projection_chains = event_chains(projection)
    before = _replay(history, proposed.instrument, actions, horizon,
                     fractional_deliverable=fractional_deliverable)
    after = _replay(candidate, proposed.instrument, actions, horizon,
                    fractional_deliverable=fractional_deliverable)
    convergence = _convergence(before, after, cutoff, horizon)
    if convergence < horizon:
        horizon = convergence
        before = _replay(history, proposed.instrument, actions, horizon,
                         fractional_deliverable=fractional_deliverable)
        after = _replay(candidate, proposed.instrument, actions, horizon,
                        fractional_deliverable=fractional_deliverable)
    # Preserve the original branch's exposure even if the proposal closes it earlier.
    exposures = _interval_union((*before.exposure, *after.exposure))
    history_requirements = tuple(span for span in exposures if span.end < proposed.day)
    requirements = tuple(span for span in exposures if span.end >= proposed.day)
    reasons = {reason for reason in (before.issue, after.issue) if reason}
    try:
        _cash(candidate)
    except ValueError:
        reasons.add("cash_deficit")
    except ArithmeticError:
        reasons.add("nonfinite_accounting")
    episodes = sorted(set((*before.episodes, *after.episodes)))
    # Check continuity from each opening execution, even when its split requirement is empty.
    for episode in episodes:
        interval = exposure_after(episode.start, episode.end)
        result = admit_fixture(interval, listing, mappings, evidence, policy=policy, now=now,
                               execution_day=episode.start)
        reasons.update(result.reasons)
        if interval and result.accepted:
            expected = frozenset(relevant_chains(projection_chains, interval))
            if expected != result.lineage:
                reasons.add("projection_evidence_mismatch")
    # An empty split interval still needs identity and checks for known boundary blockers.
    boundary = admit_fixture(None, listing, mappings, evidence, policy=policy, now=now,
                             execution_day=proposed.day)
    reasons.update(boundary.reasons)
    return TradeAssessment(horizon, requirements, history_requirements, before, after, tuple(sorted(reasons)))


class ImpactKind(StrEnum):
    NO_ACCOUNTING_CHANGE = "no_accounting_change"
    REVIEW_REQUIRED = "review_required"
    INVALID_HISTORY = "invalid_candidate_history"
    UNSUPPORTED = "unsupported_candidate"
    CONFLICT = "evidence_conflict"


@dataclass(frozen=True)
class Impact:
    kind: ImpactKind
    instrument: int
    accepted: tuple[Action, ...]
    candidate: tuple[Action, ...]
    assessment_revision: str
    assessed_portfolios: tuple[int, ...] = ()
    portfolios: tuple[tuple[int, Replay, Replay], ...] = ()
    diagnostic: str | None = None
    financially_equivalent: bool | None = None
    exposure_changed_portfolios: tuple[int, ...] = ()

    @property
    def blocks_dependents(self):
        return self.kind is not ImpactKind.NO_ACCOUNTING_CHANGE

    @property
    def supplied_histories_valid(self):
        if not self.supplied_assessment_completed or not self.assessed_portfolios:
            return None
        return self.kind is not ImpactKind.INVALID_HISTORY

    @property
    def supplied_assessment_completed(self):
        return self.kind not in (ImpactKind.CONFLICT, ImpactKind.UNSUPPORTED)

    @property
    def impact_completeness(self):
        return "unknown"

    @property
    def activation_authorized(self):
        return False

    @property
    def read_policy(self):
        return "last_accepted_with_warning" if self.blocks_dependents else "accepted"


def compare_projections(instrument: int, histories: tuple[PortfolioHistory, ...],
                        accepted: tuple[Action, ...], candidate: tuple[Action, ...], cutoff: date, *,
                        cutoffs: tuple[date, ...] = (), mapping_compatible=True,
                        fractional_deliverable=False) -> Impact:
    """Compare supplied histories only. No affected-portfolio discovery or approval."""
    if (type(cutoff) is not date or any(type(day) is not date or day > cutoff for day in cutoffs)
            or type(instrument) is not int or instrument <= 0):
        raise ValueError("invalid_impact_scope")
    histories = tuple(sorted(histories, key=lambda item: item.portfolio))
    if len({h.portfolio for h in histories}) != len(histories):
        raise ValueError("duplicate_portfolio_history")
    revision = _impact_revision(instrument, histories, accepted, candidate, cutoff, cutoffs,
                                mapping_compatible, fractional_deliverable)
    old_actions = normalize_actions(accepted, through=cutoff)
    if not mapping_compatible:
        return Impact(ImpactKind.CONFLICT, instrument, accepted, candidate, revision,
                      diagnostic="mapping_conflict")
    try:
        # Absence from a candidate batch leaves the previous event intact.
        new_actions = normalize_actions((*accepted, *candidate), through=cutoff)
    except ValueError as error:
        kind = ImpactKind.CONFLICT if str(error) == "event_conflict" else ImpactKind.UNSUPPORTED
        return Impact(kind, instrument, accepted, candidate, revision, diagnostic=str(error))
    affected = []
    exposure_changed = []
    invalid = False
    for history in histories:
        if not any(t.instrument == instrument and t.day <= cutoff for t in history.executions):
            continue
        previous = _replay(history, instrument, old_actions, cutoff, cutoffs,
                           fractional_deliverable=fractional_deliverable)
        proposed = _replay(history, instrument, new_actions, cutoff, cutoffs,
                           fractional_deliverable=fractional_deliverable)
        if previous != proposed:
            affected.append((history.portfolio, previous, proposed))
        if (previous.exposure, previous.episodes, previous.flat_changes) != (
            proposed.exposure, proposed.episodes, proposed.flat_changes
        ):
            exposure_changed.append(history.portfolio)
        invalid |= bool(proposed.issue)
    old_values = tuple((e.day, e.multiplier()) for e in old_actions)
    new_values = tuple((e.day, e.multiplier()) for e in new_actions)
    financially_equivalent = old_values == new_values
    kind = (ImpactKind.INVALID_HISTORY if invalid else ImpactKind.REVIEW_REQUIRED
            if not financially_equivalent or exposure_changed else ImpactKind.NO_ACCOUNTING_CHANGE)
    return Impact(kind, instrument, accepted, candidate, revision,
                  tuple(h.portfolio for h in histories), tuple(affected),
                  financially_equivalent=financially_equivalent,
                  exposure_changed_portfolios=tuple(exposure_changed))


@dataclass(frozen=True)
class Scope:
    database: str
    epoch: str
    physical_target: str
    instrument: int
    mapping: str
    evidence: str
    projection: str
    ledger: str
    candidate: str

    def __post_init__(self):
        if type(self.instrument) is not int or self.instrument <= 0 or any(
            type(value) is not str or not value.strip() for value in (
                self.database, self.epoch, self.physical_target, self.mapping, self.evidence,
                self.projection, self.ledger, self.candidate,
            )
        ):
            raise ValueError("invalid_scope")


def require_current_scope(captured: Scope, current: Scope) -> None:
    if type(captured) is not Scope or type(current) is not Scope or captured != current:
        raise ValueError("stale_scope")


def require_current_impact(captured: Impact, current: Impact,
                           captured_scope: Scope, current_scope: Scope) -> None:
    """Reject reuse of a provisional comparison. Equality never grants activation."""
    require_current_scope(captured_scope, current_scope)
    if (captured.instrument != captured_scope.instrument or current.instrument != current_scope.instrument
            or captured.assessment_revision != current.assessment_revision):
        raise ValueError("stale_impact")


def _impact_revision(instrument, histories, accepted, candidate, cutoff, cutoffs,
                     mapping_compatible, fractional_deliverable):
    def event_set(events):
        return sorted({_revision("scoped-action", asdict(event)) for event in events})

    inventory = [
        [history.portfolio, [asdict(t) for t in sorted(history.executions, key=lambda t: t.identity)],
         [asdict(c) for c in history.cash]]
        for history in histories
    ]
    return _revision("provisional-impact", [instrument, cutoff, sorted(set(cutoffs)),
                     mapping_compatible, fractional_deliverable, event_set(accepted),
                     event_set(candidate), inventory])


def _revision(kind, value):
    def encode(value):
        if type(value) is date:
            return value.isoformat()
        if type(value) is Decimal:
            return value.as_integer_ratio()
        raise TypeError("unsupported_revision_value")

    payload = json.dumps([kind, 1, value], sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                         allow_nan=False, default=encode)
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def evidence_revision(scope: Scope, observation_ids: tuple[str, ...]) -> str:
    binding = [scope.database, scope.epoch, scope.physical_target, scope.instrument, scope.mapping]
    return _revision("action-evidence", [binding, scope.evidence, sorted(set(observation_ids))])


def projection_revision(scope: Scope, actions: tuple[Action, ...]) -> str:
    binding = [scope.database, scope.epoch, scope.physical_target, scope.instrument]
    return _revision("action-projection", [binding, [
        [event.day.isoformat(), event.multiplier().hex()] for event in normalize_actions(actions)
    ]])


def portfolio_revision(database: str, epoch: str, portfolio: int, cash: str, ledger: str,
                       instruments: tuple[int, ...], projection_revisions: dict[int, str]) -> str:
    return _revision("action-portfolio", [database, epoch, portfolio, cash, ledger, [
        [instrument, projection_revisions[instrument]] for instrument in sorted(set(instruments))
    ]])
