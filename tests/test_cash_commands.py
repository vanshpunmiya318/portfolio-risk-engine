from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event

import pytest

from managed_fixtures import create_v1
from riskengine.db import lifecycle, maintenance
from riskengine.db.application_transactions import TransactionError
from riskengine.db.cash_commands import CASH_DEPOSIT, CASH_WITHDRAWAL, cash_commands, parse_cash_amount
from riskengine.db.operation_receipts import DurableExecutor
from riskengine.db.portfolios import get_portfolio_subperiod_return, get_total_portfolio_equity
from riskengine.db.transactions import get_cash_balance, get_cost_basis, get_net_cash_flows, get_positions
from test_operation_receipts import context, counts, grant


@pytest.fixture
def ledger(tmp_path):
    path = lifecycle.create_database(tmp_path / "managed", schema=2)
    with closing(lifecycle.get_connection(path)) as db, db:
        db.execute("INSERT INTO portfolios VALUES (1,'Cash','USD'), (2,'Other','EUR'), (3,'Inherited','GBP')")
    return path


def record(path, command=CASH_DEPOSIT, amount="100.25", date="2026-01-06", key=1, portfolio=1, expected=None):
    return DurableExecutor(grant(path)).execute(
        command, expected=expected or context(path), operation_id=key.to_bytes(16, "big"),
        portfolio_id=portfolio, values={"amount": amount, "date": date},
    )


def check_rejection(reason, operation):
    with pytest.raises(TransactionError) as error:
        operation()
    assert (error.value.reason, error.value.outcome) == (reason, "rolled_back")


@pytest.mark.parametrize("raw", [True, 1, 0.125, "", ".1", "1.", "-1", "+1", "1e1", " 1", "1 ",
                                 "1,000", "NaN", "Infinity", "0", "0.0000009", "1000000000001",
                                 "0.1234567890123456", "1" * 65, "\u0661"])
def test_amount_policy_rejects_invalid_input(raw):
    with pytest.raises(ValueError):
        parse_cash_amount(raw)


@pytest.mark.parametrize(("raw", "expected"), [
    ("000100.25000", 100.25), ("0.000001", 0.000001), ("1000000000000", 1e12),
    ("0.125", 0.125), ("0.12345678901234500", 0.123456789012345),
])
def test_amount_policy_preserves_supported_decimal(raw, expected):
    assert parse_cash_amount(raw) == expected


def test_empty_same_day_replay_conflicts_and_full_withdrawal(ledger):
    first = record(ledger, date="2026-01-03")
    assert record(ledger, amount="000100.2500", date="2026-01-03") == first
    with closing(lifecycle.get_connection(ledger, read_only=True)) as db:
        assert get_cash_balance(db, 1, "2026-01-03") == 100.25
        assert get_total_portfolio_equity(db, 1, "2026-01-03") == 100.25
    for args in ({"amount": "100.26", "date": "2026-01-03"}, {"date": "2026-01-04"},
                 {"command": CASH_WITHDRAWAL, "date": "2026-01-03"}, {"portfolio": 2, "date": "2026-01-03"}):
        check_rejection("operation_conflict", lambda: record(ledger, **args))
    record(ledger, amount="50", key=2)
    check_rejection("insufficient_cash", lambda: record(ledger, CASH_WITHDRAWAL, "150.26", key=3))
    record(ledger, CASH_WITHDRAWAL, "150.25", key=4)
    assert counts(ledger) == (3, 3)
    with closing(lifecycle.get_connection(ledger, read_only=True)) as db:
        assert get_cash_balance(db, 1, "2026-01-06") == 0
        assert get_net_cash_flows(db, 1, "2026-01-06") == 0
        assert get_cash_balance(db, 2, "2026-01-06") == 0
        assert db.execute("SELECT DISTINCT currency,source FROM cash_flows").fetchall() == [("USD", "local_app")]
    check_rejection("unsupported_cash_currency", lambda: record(ledger, portfolio=3, key=5))


def test_clock_utc_replay_and_baseline_recheck(ledger):
    current = datetime(2028, 3, 1, 0, 30, tzinfo=timezone(timedelta(hours=1)))
    deposit, _ = cash_commands(lambda: current)
    assert current.astimezone(timezone.utc).date().isoformat() == "2028-02-29"
    check_rejection("future_cash_date", lambda: record(ledger, deposit, date="2028-03-01"))
    check_rejection("invalid_cash_input", lambda: record(ledger, deposit, date="2027-02-29"))
    check_rejection("invalid_cash_input", lambda: record(ledger, deposit, date="20280229"))
    receipt = record(ledger, deposit, date="2028-02-29")
    current -= timedelta(days=1)
    with closing(lifecycle.get_connection(ledger)) as db, db:
        db.execute("INSERT INTO cash_flows VALUES (2,1,'2028-01-01','WITHDRAWAL',5,'USD','fixture')")
    assert record(ledger, deposit, date="2028-02-29") == receipt
    check_rejection("invalid_existing_ledger", lambda: record(ledger, deposit, date="2027-12-31", key=2))
    assert counts(ledger) == (2, 1)


def test_backdated_withdrawal_invalidates_later_withdrawal(ledger):
    record(ledger, date="2026-01-01")
    record(ledger, CASH_WITHDRAWAL, "90", "2026-01-10", key=2)
    check_rejection("insufficient_cash", lambda: record(ledger, CASH_WITHDRAWAL, "20", "2026-01-05", key=3))
    assert counts(ledger) == (2, 2)


def test_adopted_split_history_and_cash_adjusted_returns(ledger, tmp_path):
    record(ledger, amount="100", date="2026-01-01")
    with closing(lifecycle.get_connection(ledger)) as db, db:
        db.execute("INSERT INTO instruments(id,ticker,name,asset_type,currency,primary_source) VALUES (1,'X','X','ETF','USD','test')")
        db.execute("INSERT INTO transactions VALUES (1,1,1,'2026-01-03','BUY',4,20,'USD','fixture')")
        db.execute("INSERT INTO corporate_actions VALUES (1,1,'2026-01-04','SPLIT',2,'fixture','fixture')")
        for day, close in [("2026-01-04", 10), ("2026-01-05", 10), ("2026-01-06", 10)]:
            db.execute("""INSERT INTO prices(instrument_id,date,open,high,low,close,adjusted_close,source,fetched_at)
                       VALUES (1,?,?,?,?,?,?,'test','fixture')""", (day, close, close, close, close, close))
    adopted = lifecycle.adopt_database(ledger, tmp_path / "adopted")
    check_rejection("insufficient_cash", lambda: record(adopted, CASH_WITHDRAWAL, "25", "2026-01-02", key=2))
    record(adopted, amount="50", date="2026-01-05", key=2)
    record(adopted, CASH_WITHDRAWAL, "25", "2026-01-06", key=3)
    with closing(lifecycle.get_connection(adopted, read_only=True)) as db:
        assert get_positions(db, 1, "2026-01-06").quantity.tolist() == [8]
        assert get_cost_basis(db, 1, "2026-01-06").total_cost.tolist() == [80]
        assert get_cash_balance(db, 1, "2026-01-06") == 45
        assert get_total_portfolio_equity(db, 1, "2026-01-06") == 125
        assert get_total_portfolio_equity(db, 1, "2026-01-06") - get_net_cash_flows(db, 1, "2026-01-06") == 0
        for start, end in [("2026-01-04","2026-01-05"), ("2026-01-05","2026-01-06")]:
            assert get_portfolio_subperiod_return(db, 1, start, end) == 0
    assert counts(ledger) == (1, 1)
    assert counts(adopted) == (3, 3)


@pytest.mark.parametrize(("day", "currency", "amount", "reason"), [
    ("2026-02-30", "USD", 100, "invalid_existing_ledger"),
    ("2026-01-01", "EUR", 100, "currency_conflict"),
    ("2026-01-01", "USD", float("inf"), "invalid_existing_ledger"),
    ("2026-01-01", "USD", 1e100, "cash_amount_swallowed"),
])
def test_existing_invalid_or_swallowed_amount(ledger, day, currency, amount, reason):
    with closing(lifecycle.get_connection(ledger)) as db, db:
        db.execute("INSERT INTO cash_flows VALUES (1,1,?,'DEPOSIT',?,?,'fixture')", (day, amount, currency))
    check_rejection(reason, lambda: record(ledger, date="2026-03-01", amount="0.125"))
    assert counts(ledger) == (1, 0)


def test_existing_aggregate_overflow(ledger):
    with closing(lifecycle.get_connection(ledger)) as db, db:
        db.execute("INSERT INTO cash_flows VALUES (1,1,'2026-01-01','DEPOSIT',1e308,'USD','fixture')")
        db.execute("INSERT INTO cash_flows VALUES (2,1,'2026-01-02','DEPOSIT',1e308,'USD','fixture')")
    check_rejection("invalid_existing_ledger", lambda: record(ledger))
    assert counts(ledger) == (2, 0)


def test_strict_cash_sum_distinguishes_empty_from_indeterminate(ledger):
    with closing(lifecycle.get_connection(ledger)) as db, db:
        assert get_net_cash_flows(db, 1, "2026-01-06", require_finite=True) == 0
        db.executemany("INSERT INTO cash_flows VALUES (?,1,'2026-01-01',?,?,'USD','fixture')",
                       [(1, "DEPOSIT", float("inf")), (2, "WITHDRAWAL", float("inf"))])
        assert db.execute("SELECT SUM(CASE flow_type WHEN 'DEPOSIT' THEN amount ELSE -amount END) "
                          "FROM cash_flows").fetchone() == (None,)
        assert get_net_cash_flows(db, 1, "2026-01-06") == 0
        with pytest.raises(ArithmeticError, match="Indeterminate"):
            get_net_cash_flows(db, 1, "2026-01-06", require_finite=True)


def test_cash_command_refuses_managed_v1(tmp_path, ledger):
    v1 = create_v1(tmp_path / "older")
    committed = context(ledger)
    with pytest.raises(TransactionError) as error:
        record(v1, expected=committed)
    assert (error.value.reason, error.value.outcome) == ("authorization_denied", "not_started")
    assert error.value.__cause__.reason == "schema_version"
    with closing(lifecycle.get_connection(v1, read_only=True)) as db:
        assert db.execute("SELECT COUNT(*) FROM cash_flows").fetchone() == (0,)


def test_missing_prices_allow_distinct_identical_deposits(ledger):
    record(ledger, amount="100", date="2026-01-01")
    with closing(lifecycle.get_connection(ledger)) as db, db:
        db.execute("INSERT INTO instruments(id,ticker,name,asset_type,currency,primary_source) VALUES (1,'X','X','ETF','USD','test')")
        db.execute("INSERT INTO transactions VALUES (1,1,1,'2026-01-03','BUY',4,20,'USD','fixture')")
    first = record(ledger, amount="0.125", key=2)
    second = record(ledger, amount="0.125", key=3)
    assert first.effect_id != second.effect_id
    assert counts(ledger) == (3, 3)
    with closing(lifecycle.get_connection(ledger, read_only=True)) as db:
        assert get_cash_balance(db, 1, "2026-01-06") == 20.25
        assert get_positions(db, 1, "2026-01-06").quantity.tolist() == [4]


@pytest.mark.parametrize(("quantity", "price"), [(float("inf"), 1), (1e200, 1e200)])
def test_invalid_trade_operands_or_product(ledger, quantity, price):
    with closing(lifecycle.get_connection(ledger)) as db, db:
        db.execute("INSERT INTO instruments(id,ticker,name,asset_type,currency,primary_source) VALUES (1,'X','X','ETF','USD','test')")
        db.execute("INSERT INTO transactions VALUES (1,1,1,'2026-01-03','BUY',?,?,'USD','fixture')", (quantity, price))
    check_rejection("invalid_existing_ledger", lambda: record(ledger))
    assert counts(ledger) == (0, 0)


def test_missing_instrument_is_refused_by_managed_integrity_gate(ledger):
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("INSERT INTO transactions VALUES (1,1,42,'2026-01-03','BUY',4,20,'USD','fixture')")
    with pytest.raises(TransactionError) as error:
        record(ledger)
    assert (error.value.reason, error.value.outcome) == ("authorization_denied", "not_started")
    assert error.value.__cause__.reason == "incompatible_schema"
    assert counts(ledger) == (0, 0)


def test_inflight_lookup_and_validation_selector_refusal(ledger):
    expected = context(ledger)
    inside, release = Event(), Event()

    def pause(select, parameters, baseline):
        CASH_DEPOSIT.validate_after(select, parameters, baseline)
        inside.set()
        assert release.wait(10)

    with ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(record, ledger, replace(CASH_DEPOSIT, validate_after=pause))
        try:
            assert inside.wait(10)
            assert DurableExecutor(grant(ledger)).lookup(
                expected=expected, operation_id=(1).to_bytes(16, "big"), portfolio_id=1,
            ) is None
            assert counts(ledger) == (0, 0)
        finally:
            release.set()
        assert pending.result(timeout=10).effect_id == 1

    def write_during_validation(select, parameters, baseline):
        select("DELETE FROM cash_flows WHERE portfolio_id=?", (parameters[0],))

    check_rejection("forbidden_sql", lambda: record(
        ledger, replace(CASH_DEPOSIT, validate_after=write_during_validation), key=2,
    ))
    assert counts(ledger) == (1, 1)


def test_lost_acknowledgement_across_process_restart(ledger):
    script = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from test_cash_commands import record
record(Path(sys.argv[2]))
os._exit(19)
"""
    args = [sys.executable, "-B", "-c", script, str(Path(__file__).parent), str(ledger)]
    assert subprocess.run(args, timeout=25).returncode == 19
    receipt = DurableExecutor(grant(ledger)).lookup(
        expected=context(ledger), operation_id=(1).to_bytes(16, "big"), portfolio_id=1,
    )
    assert receipt is not None and record(ledger, amount="100.250") == receipt
    assert counts(ledger) == (1, 1)


def test_hot_journal_requires_preservation_before_cash_entry(ledger):
    record(ledger)
    expected = context(ledger)
    with closing(lifecycle.get_connection(ledger)) as db, db:
        db.execute("UPDATE portfolios SET name=? WHERE id=1", ("a" * 1_000_000,))
    script = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA cache_size=4')
db.execute('BEGIN IMMEDIATE')
db.execute('UPDATE portfolios SET name=? WHERE id=1', ('b' * 1_100_000,))
os._exit(19)
"""
    assert subprocess.run([sys.executable, "-B", "-c", script, str(ledger)], timeout=15).returncode == 19
    journal = ledger.with_name(ledger.name + "-journal")
    interrupted = ledger.read_bytes(), journal.read_bytes()
    with pytest.raises(TransactionError) as error:
        record(ledger, key=2, expected=expected)
    assert (error.value.reason, error.value.outcome) == ("recovery_required", "not_started")
    assert (ledger.read_bytes(), journal.read_bytes()) == interrupted
    recovered = maintenance.recover_database(ledger.parent)
    assert ((recovered.preserved / ledger.name).read_bytes(),
            (recovered.preserved / journal.name).read_bytes()) == interrupted
    assert context(ledger) == expected
    record(ledger, key=2)
    assert counts(ledger) == (2, 2)


@pytest.mark.parametrize(("trade_currency", "instrument_currency"), [("EUR", "USD"), ("USD", "EUR")])
def test_closed_trade_history_still_requires_consistent_currency(ledger, trade_currency, instrument_currency):
    with closing(lifecycle.get_connection(ledger)) as db, db:
        db.execute("INSERT INTO instruments(id,ticker,name,asset_type,currency) VALUES (1,'X','X','ETF',?)",
                   (instrument_currency,))
        db.execute("INSERT INTO cash_flows VALUES (1,1,'2026-01-01','DEPOSIT',100,'USD','fixture')")
        db.execute("""INSERT INTO transactions VALUES
                   (1,1,1,'2026-01-03','BUY',4,20,?,'fixture'),
                   (2,1,1,'2026-01-04','SELL',4,20,?,'fixture')""", (trade_currency, trade_currency))
    check_rejection("currency_conflict", lambda: record(ledger))
    assert counts(ledger) == (1, 0)


def test_concurrent_withdrawals_restart_lookup_and_restore_fencing(ledger):
    original = context(ledger)
    record(ledger, amount="100")
    bundle = maintenance.create_backup(ledger.parent)

    def withdraw(key):
        try:
            return record(ledger, CASH_WITHDRAWAL, "80", key=key)
        except TransactionError as error:
            assert (error.reason, error.outcome) == ("insufficient_cash", "rolled_back")
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(withdraw, (2, 3)))
    [(index, receipt)] = [(i, result) for i, result in enumerate(results, 2) if result is not None]
    assert counts(ledger) == (2, 2)
    # A fresh executor recovers a committed result even if the user never saw the acknowledgement.
    assert DurableExecutor(grant(ledger)).lookup(expected=original, operation_id=index.to_bytes(16, "big"), portfolio_id=1) == receipt
    assert record(ledger, CASH_WITHDRAWAL, "80.00", key=index) == receipt
    maintenance.restore_backup(bundle, ledger.parent)
    check_rejection("stale_context", lambda: record(ledger, CASH_WITHDRAWAL, "80", key=index, expected=original))
    assert counts(ledger) == (1, 1)
