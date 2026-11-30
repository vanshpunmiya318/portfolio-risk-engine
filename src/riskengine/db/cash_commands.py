"""Private, append-only cash commands for the managed receipt executor."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from functools import partial
import math
import re

import pandas as pd

from riskengine.api.portfolio_management import BASE_CURRENCIES, MAX_CLIENT_ID
from riskengine.db.application_transactions import TransactionError
from riskengine.db.instruments import normalise_ticker
from riskengine.db.operation_receipts import CommandDefinition
from riskengine.db.portfolios import MissingHistoricalPriceError, _validate_holding_coverage, value_positions
from riskengine.db.transactions import (
    DAILY_CASH_EVENTS, fold_cash_events, get_net_cash_flows, get_net_trade_cash,
    get_positions, validate_transaction_records,
)


_AMOUNT = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_FIELDS = (("date", "date"), ("flow_type", "text"), ("amount", "number"),
           ("currency", "text"), ("source", "text"))
def parse_cash_amount(value: str) -> float:
    """Accept plain decimal digits, optionally followed by a fractional part."""
    if type(value) is not str or len(value) > 64 or not _AMOUNT.fullmatch(value):
        raise ValueError("Expected a bounded plain decimal amount.")
    amount = Decimal(value)
    digits = value.rstrip("0").rstrip(".") if "." in value else value
    significant = digits.replace(".", "").lstrip("0")
    if not Decimal("0.000001") <= amount <= Decimal("1000000000000") or len(significant) > 15:
        raise ValueError("Cash amount is outside the supported range or precision.")
    binary = float(amount)
    if Decimal(repr(binary)) != amount:
        raise ValueError("Cash amount cannot round-trip through SQLite REAL.")
    return binary


def _calendar(value) -> date:
    if type(value) is not str or len(value) != 10:
        raise ValueError("Expected a canonical calendar date.")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("Expected a canonical calendar date.")
    return parsed


def _utc_now():
    return datetime.now(timezone.utc)


def _reject(reason):
    raise TransactionError(reason, "operation", "unknown")


def _bind(flow_type, select, portfolio_id, values):
    if not isinstance(values, Mapping) or set(values) != {"date", "amount"}:
        _reject("invalid_cash_input")
    try:
        _calendar(values["date"])
        amount = parse_cash_amount(values["amount"])
    except ValueError:
        _reject("invalid_cash_input")
    currency, = select("SELECT currency FROM portfolios WHERE id = ?", (portfolio_id,))[0]
    if portfolio_id > MAX_CLIENT_ID:
        _reject("portfolio_unavailable")
    return dict(date=values["date"], flow_type=flow_type, amount=amount,
                currency=currency, source="local_app")


def _positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _validate_history(select, portfolio_id, currency):
    trades = select("""
        SELECT t.date,t.id,t.instrument_id,i.ticker,t.transaction_type,t.quantity,
               t.price,t.currency,i.currency
        FROM transactions t LEFT JOIN instruments i ON i.id=t.instrument_id
        WHERE t.portfolio_id=?
    """, (portfolio_id,))
    flows = select("SELECT date,flow_type,amount,currency FROM cash_flows WHERE portfolio_id=?",
                   (portfolio_id,))
    splits = select("""
        SELECT instrument_id,ex_date,ratio,action_type FROM corporate_actions
        WHERE instrument_id IN (SELECT instrument_id FROM transactions WHERE portfolio_id=?)
    """, (portfolio_id,))
    coverage = select("""
        SELECT start_date,end_date FROM corporate_action_coverage
        WHERE instrument_id IN (SELECT instrument_id FROM transactions WHERE portfolio_id=?)
          AND source='tiingo'
    """, (portfolio_id,))
    try:
        for day, _, _, ticker, kind, quantity, price, trade_currency, instrument_currency in trades:
            _calendar(day)
            if (not isinstance(ticker, str) or not ticker.strip() or kind not in ("BUY", "SELL")
                    or not _positive(quantity) or not _positive(price) or not math.isfinite(quantity * price)):
                _reject("invalid_existing_ledger")
            if trade_currency != currency or instrument_currency != currency:
                _reject("currency_conflict")
        for day, kind, amount, recorded_currency in flows:
            _calendar(day)
            if kind not in ("DEPOSIT", "WITHDRAWAL") or not _positive(amount):
                _reject("invalid_existing_ledger")
            if recorded_currency != currency:
                _reject("currency_conflict")
        for _, day, ratio, kind in splits:
            _calendar(day)
            if kind != "SPLIT" or not _positive(ratio):
                _reject("invalid_existing_ledger")
        for start, end in coverage:
            if _calendar(start) > _calendar(end):
                _reject("invalid_existing_ledger")
        validate_transaction_records(
            pd.DataFrame([row[:6] for row in trades],
                         columns=["date", "id", "instrument_id", "ticker", "transaction_type", "quantity"]),
            pd.DataFrame([row[:3] for row in splits], columns=["instrument_id", "ex_date", "ratio"]),
            require_finite=True,
        )
    except (ValueError, OverflowError):
        _reject("invalid_existing_ledger")


def _cash_at(select, portfolio_id, day):
    reader = _LedgerReads(select)
    external = get_net_cash_flows(reader, portfolio_id, day, require_finite=True)
    trade = get_net_trade_cash(reader, portfolio_id, day, require_finite=True)
    if not math.isfinite(external + trade):
        raise ArithmeticError("Non-finite cash components")
    return external, external + trade


def recorded_cash_summary(select, portfolio_id, currency, day):
    """Validate the recorded history and read cash components in the caller's snapshot."""
    _validate_history(select, portfolio_id, currency)
    try:
        fold_cash_events(select(DAILY_CASH_EVENTS, (portfolio_id, portfolio_id)), require_finite=True)
        return _cash_at(select, portfolio_id, day)
    except (ValueError, ArithmeticError):
        _reject("invalid_existing_ledger")


def _balances(select, portfolio_id, extra_day, *, projected):
    try:
        folded = fold_cash_events(select(DAILY_CASH_EVENTS, (portfolio_id, portfolio_id)), require_finite=True)
        checks = {}
        for day in sorted(set(folded) | {extra_day}):
            external, cash = _cash_at(select, portfolio_id, day)
            checks[day] = (folded.get(day, (0.0, 0.0))[0], external, cash)
        return folded, checks
    except ArithmeticError:
        _reject("nonfinite_cash" if projected else "invalid_existing_ledger")
    except ValueError:
        _reject("insufficient_cash" if projected else "invalid_existing_ledger")


@dataclass(frozen=True)
class _ReadRows:
    rows: tuple

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _LedgerReads:
    """Minimal adapter for the existing position and coverage read kernels."""

    def __init__(self, select):
        self._select = select

    def execute(self, sql, params=()):
        return _ReadRows(self._select(sql, params))


def _invested_value(select, portfolio_id, day):
    reader = _LedgerReads(select)
    positions = get_positions(reader, portfolio_id, day)
    if any(not math.isfinite(quantity) for quantity in positions.quantity):
        _reject("invalid_existing_ledger")

    def prices(tickers, cutoff):
        placeholders = ",".join("?" for _ in tickers)
        rows = select(f"""
            SELECT i.ticker,p.date,p.close,p.adjusted_close,p.source
            FROM prices p JOIN instruments i ON i.id=p.instrument_id
            WHERE i.ticker IN ({placeholders}) AND p.date=(
                SELECT MAX(date) FROM prices WHERE instrument_id=i.id AND date<=?
            )
            ORDER BY i.ticker
        """, (*(normalise_ticker(ticker) for ticker in tickers), cutoff))
        if any(not _positive(close if source == "tiingo" else adjusted)
               for _, _, close, adjusted, source in rows):
            raise MissingHistoricalPriceError("No finite valuation price available.")
        frame = pd.DataFrame(rows, columns=["ticker", "date", "close", "adjusted_close", "source"])
        frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
        if frame["date"].isna().any():
            raise MissingHistoricalPriceError("No usable valuation date available.")
        return frame

    try:
        holdings = value_positions(positions, day, None, False, prices,
                                   lambda ticker, cutoff: _validate_holding_coverage(reader, portfolio_id, ticker, cutoff))
    except (MissingHistoricalPriceError, OverflowError):
        return None
    except ValueError as error:
        if str(error).startswith("Incomplete corporate action coverage"):
            return None
        raise
    if not all(map(math.isfinite, holdings.market_value)):
        return None
    invested = float(holdings.market_value.sum())
    return invested if math.isfinite(invested) else None


def _before(clock, select, parameters):
    portfolio_id, day, _, _, currency, _ = parameters
    if _calendar(day) > clock().astimezone(timezone.utc).date():
        _reject("future_cash_date")
    # Adopted metadata such as GBP remains readable. Entry uses the same USD/EUR policy as creation.
    if currency not in BASE_CURRENCIES:
        _reject("unsupported_cash_currency")
    _validate_history(select, portfolio_id, currency)
    return _balances(select, portfolio_id, day, projected=False)


def _after(select, parameters, baseline):
    portfolio_id, day, flow_type, _, _, _ = parameters
    original_fold, original = baseline
    projected_fold, projected = _balances(select, portfolio_id, day, projected=True)
    prior_daily, prior_external, prior_cash = original[day]
    daily, external, cash = projected[day]
    prior_events = [entry for event, entry in original_fold.items() if event <= day]
    prior_running = prior_events[-1][1] if prior_events else 0.0
    direction = 1 if flow_type == "DEPOSIT" else -1
    before = (prior_daily, prior_external, prior_cash, prior_running)
    after = (daily, external, cash, projected_fold[day][1])
    if any(direction * new <= direction * old for old, new in zip(before, after, strict=True)):
        _reject("cash_amount_swallowed")
    for cutoff, (_, _, balance) in projected.items():
        if cutoff < day:
            continue
        invested = _invested_value(select, portfolio_id, cutoff)
        if invested is not None and math.isfinite(invested + original[cutoff][2]) and not math.isfinite(invested + balance):
            _reject("nonfinite_cash")


def cash_commands(clock=_utc_now):
    """Return the two trusted definitions. The injectable clock returns an aware datetime."""
    return tuple(
        CommandDefinition(kind, "cash_flows", _FIELDS, bind_values=partial(_bind, flow_type),
                          validate_before=partial(_before, clock), validate_after=_after)
        for kind, flow_type in (("cash_deposit", "DEPOSIT"), ("cash_withdrawal", "WITHDRAWAL"))
    )


CASH_DEPOSIT, CASH_WITHDRAWAL = cash_commands()
