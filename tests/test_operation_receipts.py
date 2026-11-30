from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import subprocess
import sys
from threading import Event
from time import monotonic, sleep

import pytest

from managed_fixtures import create_v1

from riskengine.db import lifecycle, maintenance
from riskengine.db.application_transactions import RENAME_PORTFOLIO, Transaction, TransactionError, TransactionExecutor
from riskengine.db.application_writes import ApplicationWriteError, ApplicationWrites
from riskengine.db.maintenance_lock import pending_path
from riskengine.db.operation_receipts import CommandDefinition, CommittedReceipt, DurableExecutor


COMMAND = CommandDefinition("fixture_append", "cash_flows", (
    ("date", "date"), ("flow_type", "text"), ("amount", "number"), ("currency", "text"), ("source", "text"),
))
VALUES = {"date": "2026-01-05", "flow_type": "DEPOSIT", "amount": 10, "currency": "USD", "source": "fixture"}
KEY = b"o" * 16


def context(path):
    with closing(lifecycle.get_connection(path, read_only=True)) as db:
        return lifecycle.read_database_metadata(db)


def grant(path, *, mode="override", protected=True):
    return ApplicationWrites(path, mode, protected=protected, data_root=str(path.parent))


def counts(path):
    with closing(lifecycle.get_connection(path, read_only=True)) as db:
        return tuple(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                     for table in ("cash_flows", "operation_receipts"))


@pytest.fixture
def managed(tmp_path):
    path = create_v1(tmp_path / "managed")
    with closing(lifecycle.get_connection(path)) as db, db:
        db.execute("INSERT INTO portfolios VALUES (1, 'First', 'USD'), (2, 'Second', 'USD')")
    maintenance.migrate_database(path.parent)
    return path


def execute(engine, expected, *, key=KEY, portfolio_id=1, command=COMMAND, **changes):
    return engine.execute(command, expected=expected, operation_id=key,
                          portfolio_id=portfolio_id, values=VALUES | changes)


def lookup(engine, expected, portfolio_id=1):
    return engine.lookup(expected=expected, operation_id=KEY, portfolio_id=portfolio_id)


def assert_failure(error, reason, outcome):
    assert (error.value.reason, error.value.outcome) == (reason, outcome)


@pytest.mark.parametrize("mode", ["v1", "v2", "durable"])
def test_managed_writer_slot_protects_probe_and_preserves_hot_journal(tmp_path, monkeypatch, mode):
    path = create_v1(tmp_path / "managed") if mode == "v1" else lifecycle.create_database(tmp_path / "managed", schema=2)
    with closing(lifecycle.get_connection(path)) as db, db:
        db.execute("INSERT INTO portfolios VALUES (1, ?, 'USD')", ("a" * 1_000_000,))
    writes = grant(path)
    identity = writes._identity(path)
    expected = context(path) if mode == "durable" else None
    journal = path.with_name(path.name + "-journal")
    worker = """
import os, sys
from pathlib import Path
from riskengine.db.application_writes import ApplicationWrites, ApplicationWriteError
path = Path(sys.argv[1])
writes = ApplicationWrites(path, 'override', protected=True, data_root=str(path.parent))
try:
    with writes._connect_portfolios(writes._identity(path)) as db:
        assert sys.argv[2] == 'crash', 'writer entered while the first process held the slot'
        db.execute('PRAGMA cache_size=4')
        db.execute('BEGIN IMMEDIATE')
        db.execute('UPDATE portfolios SET name=? WHERE id=1', ('b' * 1_100_000,))
        os._exit(19)
except ApplicationWriteError as error:
    assert sys.argv[2] == 'blocked' and error.reason == 'lock_contention'
"""

    def run_worker(action):
        return subprocess.run([sys.executable, "-B", "-c", worker, str(path), action], timeout=15).returncode

    def attempt():
        if mode == "durable":
            return execute(DurableExecutor(writes), expected)
        return TransactionExecutor(writes).run_portfolio(
            lambda tx: tx.execute(RENAME_PORTFOLIO, ("Renamed", 1)), expected_identity=identity,
        )

    probe = ApplicationWrites._probe

    def probe_with_competitor(self, *args):
        result = probe(self, *args)
        assert run_worker("blocked") == 0
        return result

    with monkeypatch.context() as patch:
        patch.setattr(ApplicationWrites, "_probe", probe_with_competitor)
        attempt()

    committed = path.read_bytes()
    assert run_worker("crash") == 19
    interrupted = path.read_bytes(), journal.read_bytes()
    assert interrupted[0] != committed and len(interrupted[1]) > 512
    with pytest.raises(TransactionError) as error:
        attempt()
    assert_failure(error, "recovery_required", "not_started")
    if mode == "durable":
        with pytest.raises(TransactionError) as status_error:
            lookup(DurableExecutor(writes), expected)
        assert_failure(status_error, "recovery_required", "unknown")
    assert (path.read_bytes(), journal.read_bytes()) == interrupted
    recovered = maintenance.recover_database(path.parent)
    assert (recovered.preserved / path.name).read_bytes() == interrupted[0]
    assert (recovered.preserved / journal.name).read_bytes() == interrupted[1]
    assert not journal.exists()
    attempt()


def test_fingerprint_deterministic_typed_and_exact():
    baseline = COMMAND.fingerprint(1, VALUES)
    assert len(baseline) == 32
    assert COMMAND.fingerprint(1, dict(reversed(list(VALUES.items())))) == baseline
    assert COMMAND.fingerprint(1, VALUES | {"amount": 10.0}) == baseline
    assert COMMAND.fingerprint(1, VALUES | {"amount": -0.0}) == COMMAND.fingerprint(1, VALUES | {"amount": 0})
    assert COMMAND.fingerprint(1, VALUES | {"amount": 10.000000001}) != baseline
    assert COMMAND.fingerprint(2, VALUES) != baseline
    changed_kind = CommandDefinition("different_command", COMMAND.table, COMMAND.fields)
    assert changed_kind.fingerprint(1, VALUES) != baseline
    for field, value in {"date": "2026-01-06", "flow_type": "WITHDRAWAL", "currency": "EUR", "source": "other"}.items():
        assert COMMAND.fingerprint(1, VALUES | {field: value}) != baseline
    assert COMMAND.fingerprint(1, VALUES | {"source": "\u00e9"}) != COMMAND.fingerprint(1, VALUES | {"source": "e\u0301"})


@pytest.mark.parametrize(("field", "value"), [
    ("amount", -float("inf")), ("amount", float("nan")), ("amount", "10"), ("amount", True),
    ("amount", 2**53 + 1), ("amount", object()), ("date", "20260105"), ("date", "2026-02-30"),
    ("date", "2026-01-05T00:00:00"), ("source", "\ud800"), ("source", "\x00"), ("source", b"bytes"),
])
def test_bad_command_fields(field, value):
    with pytest.raises(ValueError):
        COMMAND.fingerprint(1, VALUES | {field: value})


def test_requires_complete_fields_and_strict_portfolio_scope():
    with pytest.raises(ValueError, match="missing"):
        COMMAND.fingerprint(1, {"amount": 1})
    with pytest.raises(ValueError, match="Unexpected"):
        COMMAND.fingerprint(1, VALUES | {"transport": "ignored"})
    for invalid in (True, 1.0, 0, 2**63):
        with pytest.raises(ValueError, match="portfolio"):
            COMMAND.fingerprint(invalid, VALUES)


@pytest.mark.parametrize("key", [b"", bytes(16), "a" * 16, b"a" * 17, bytearray(b"a" * 16)])
def test_operation_id_validation_before_database_access(key):
    engine = DurableExecutor(None)
    expected = lifecycle.DatabaseMetadata.generate()
    with pytest.raises(ValueError, match="operation ID"):
        execute(engine, expected, key=key)
    with pytest.raises(ValueError, match="operation ID"):
        engine.lookup(expected=expected, operation_id=key, portfolio_id=1)


def test_replay_and_conflict_across_commands_and_portfolios(managed, monkeypatch):
    engine, expected = DurableExecutor(grant(managed)), context(managed)
    assert lookup(engine, expected) is None
    receipt = execute(engine, expected)
    assert receipt == CommittedReceipt(COMMAND.kind, 1, 1)
    assert lookup(engine, expected) == receipt
    assert lookup(engine, expected, portfolio_id=2) is None
    assert execute(engine, expected, key=b"i" * 16).effect_id == 2

    def unexpected(*args):
        pytest.fail("Replay or conflict invoked the effect")

    monkeypatch.setattr(CommandDefinition, "_apply", unexpected)
    assert execute(engine, expected, amount=10.0) == receipt
    for changes in ({"amount": 11}, {"portfolio_id": 2}, {
        "command": CommandDefinition("other_operation", COMMAND.table, COMMAND.fields),
    }):
        with pytest.raises(TransactionError) as error:
            execute(engine, expected, **changes)
        assert_failure(error, "operation_conflict", "rolled_back")
    with pytest.raises(TransactionError, match="portfolio_unavailable"):
        lookup(engine, expected, portfolio_id=99)
    assert counts(managed) == (2, 2)


@pytest.mark.parametrize("failure", ["receipt", "effect", "invalid_id", "control", "cross_table"])
def test_both_effect_and_receipt_rollback(managed, monkeypatch, failure):
    original_authorize = Transaction._authorize_sql
    original_apply = CommandDefinition._apply

    def authorize(tx, action, arg1, arg2, database, trigger):
        if action == sqlite3.SQLITE_INSERT and arg1 == "operation_receipts":
            return sqlite3.SQLITE_DENY
        return original_authorize(tx, action, arg1, arg2, database, trigger)

    def fail_effect(command, tx, parameters):
        if failure == "control":
            return tx._insert_receipted_effect(command.table, "COMMIT", ())
        if failure == "cross_table":
            return tx._insert_receipted_effect(command.table, "DELETE FROM database_metadata", ())
        original_apply(command, tx, parameters)
        if failure == "invalid_id":
            return True
        raise ValueError("Private injected effect failure")

    engine, expected = DurableExecutor(grant(managed)), context(managed)
    with monkeypatch.context() as faults:
        if failure == "receipt":
            faults.setattr(Transaction, "_authorize_sql", authorize)
        else:
            faults.setattr(CommandDefinition, "_apply", fail_effect)
        with pytest.raises(TransactionError) as error:
            execute(engine, expected)
        assert error.value.outcome == "rolled_back"
        assert "Private" not in str(error.value)
    assert lookup(engine, expected) is None
    assert counts(managed) == (0, 0)
    assert execute(engine, expected).effect_id == 1
    assert counts(managed) == (1, 1)


def test_concurrent_threads_and_precommit_snapshot(managed, monkeypatch):
    engine, expected = DurableExecutor(grant(managed)), context(managed)
    holding, release, competing = Event(), Event(), Event()
    original_apply = CommandDefinition._apply
    original_connect = sqlite3.connect
    invocations = []

    class ObservedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql == "BEGIN IMMEDIATE" and holding.is_set():
                competing.set()
            return super().execute(sql, parameters)

    def apply(command, tx, parameters):
        invocations.append(parameters)
        effect = original_apply(command, tx, parameters)
        holding.set()
        assert release.wait(10)
        return effect

    def connect(*args, **kwargs):
        return original_connect(*args, factory=ObservedConnection, **kwargs)

    monkeypatch.setattr(CommandDefinition, "_apply", apply)
    monkeypatch.setattr(sqlite3, "connect", connect)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(execute, engine, expected)
        try:
            assert holding.wait(10)
            assert lookup(engine, expected) is None
            second = workers.submit(execute, engine, expected)
            assert competing.wait(10)
        finally:
            release.set()
        assert first.result(timeout=10) == second.result(timeout=10)
    assert len(invocations) == 1 and counts(managed) == (1, 1)


WORKER = """
import os, sqlite3, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from test_operation_receipts import COMMAND, context, execute, grant, lookup
from riskengine.db.operation_receipts import CommandDefinition, DurableExecutor
database, signals, role = Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
engine = DurableExecutor(grant(database))
expected = context(database)
if role == 'first':
    original = CommandDefinition._apply
    def hold(command, tx, parameters):
        value = original(command, tx, parameters)
        (signals / 'holding').touch()
        deadline = time.monotonic() + 30
        while not (signals / 'release').exists():
            if time.monotonic() > deadline:
                raise TimeoutError('test writer not released')
            time.sleep(.01)
        return value
    CommandDefinition._apply = hold
    execute(engine, expected)
    os._exit(19)
if role == 'second':
    original_connect = sqlite3.connect
    class ObservedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql == 'BEGIN IMMEDIATE':
                (signals / 'competing').touch()
            return super().execute(sql, parameters)
    sqlite3.connect = lambda *args, **kwargs: original_connect(*args, factory=ObservedConnection, **kwargs)
def unexpected(*args):
    raise AssertionError('effect must not execute after winning commit')
CommandDefinition._apply = unexpected
if role == 'restart':
    receipt = lookup(engine, expected)
    assert receipt is not None and receipt.effect_id == 1
assert execute(engine, expected).effect_id == 1
"""


def _wait_signal(path, process):
    deadline = monotonic() + 30
    while not path.exists():
        assert process.poll() is None and monotonic() < deadline, f"Worker did not reach {path.name}"
        sleep(0.01)


def test_cross_process_contention_lost_ack_and_restart(managed, tmp_path):
    initial = context(managed)
    command = [sys.executable, "-B", "-c", WORKER, str(Path(__file__).parent), str(managed), str(tmp_path)]
    with subprocess.Popen([*command, "first"]) as first:
        try:
            _wait_signal(tmp_path / "holding", first)
            with subprocess.Popen([*command, "second"]) as second:
                try:
                    _wait_signal(tmp_path / "competing", second)
                finally:
                    (tmp_path / "release").touch()
                assert second.wait(timeout=20) == 0
        finally:
            (tmp_path / "release").touch()
        assert first.wait(timeout=20) == 19
    assert subprocess.run([*command, "restart"], timeout=30).returncode == 0
    assert context(managed) == initial and counts(managed) == (1, 1)


@pytest.mark.parametrize("after_commit", [False, True])
def test_commit_faults_and_reconciliation(managed, monkeypatch, after_commit):
    engine, expected = DurableExecutor(grant(managed)), context(managed)
    original_connect = sqlite3.connect

    class FaultedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql == "COMMIT":
                if after_commit:
                    super().execute(sql, parameters)
                raise sqlite3.OperationalError("injected private commit fault")
            return super().execute(sql, parameters)

    with monkeypatch.context() as faults:
        faults.setattr(sqlite3, "connect", lambda *args, **kwargs:
                       original_connect(*args, factory=FaultedConnection, **kwargs))
        with pytest.raises(TransactionError) as error:
            execute(engine, expected)
        assert_failure(error, "commit_failure", "unknown" if after_commit else "rolled_back")
    assert (lookup(engine, expected) is not None) == after_commit
    assert execute(engine, expected).effect_id == 1
    assert counts(managed) == (1, 1)


def test_authorization_and_temporary_unavailability(managed, tmp_path):
    expected = context(managed)
    for mode, protected in (("demo", True), ("historical", True), ("override", False)):
        engine = DurableExecutor(grant(managed, mode=mode, protected=protected))
        with pytest.raises(TransactionError) as error:
            execute(engine, expected)
        assert_failure(error, "authorization_denied", "not_started")
        with pytest.raises(TransactionError) as error:
            lookup(engine, expected)
        assert_failure(error, "lookup_unavailable", "unknown")
    with pytest.raises(ApplicationWriteError, match="schema_version"):
        with grant(managed).connect():
            pytest.fail("Public v1 grant admitted v2")
    legacy = create_v1(tmp_path / "legacy")
    for writer in (
        grant(legacy),
        ApplicationWrites(managed, "override", protected=True, data_root=str(legacy.parent)),
    ):
        with pytest.raises(TransactionError) as error:
            execute(DurableExecutor(writer), expected)
        assert_failure(error, "authorization_denied", "not_started")
    engine = DurableExecutor(grant(managed))
    marker = pending_path(managed)
    marker.touch()
    with pytest.raises(TransactionError) as error:
        execute(engine, expected)
    assert error.value.outcome == "not_started"
    with pytest.raises(TransactionError) as error:
        lookup(engine, expected)
    assert_failure(error, "lookup_unavailable", "unknown")
    marker.unlink()
    with closing(lifecycle.get_connection(managed)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(TransactionError) as error:
            execute(engine, expected)
        assert_failure(error, "lock_contention", "not_started")
    assert counts(managed) == (0, 0)


def test_restore_fences_old_epoch_and_retains_historical_receipts(managed):
    engine, expected = DurableExecutor(grant(managed)), context(managed)
    earlier = maintenance.create_backup(managed.parent)
    execute(engine, expected)
    later = maintenance.create_backup(managed.parent)
    maintenance.restore_backup(earlier, managed.parent)
    current = context(managed)
    assert current.database_id == expected.database_id
    assert counts(managed) == (0, 0)
    for action in (execute, lookup):
        with pytest.raises(TransactionError, match="stale_context"):
            action(engine, expected)
    # Binding an old ID explicitly to the new epoch is a new command.
    assert execute(engine, current).effect_id == 1
    maintenance.restore_backup(later, managed.parent)
    restored = context(managed)
    assert restored.active_write_epoch not in (expected.active_write_epoch, current.active_write_epoch)
    assert counts(managed) == (1, 1)
    with pytest.raises(TransactionError, match="stale_context"):
        execute(engine, expected)
    assert lookup(engine, restored) is None
    assert execute(engine, restored, key=b"n" * 16).effect_id == 2


def test_replacement_identity_and_same_history_recovery(managed, tmp_path):
    engine, original = DurableExecutor(grant(managed)), context(managed)
    execute(engine, original)
    with closing(lifecycle.get_connection(managed)) as db, db:
        db.execute("UPDATE portfolios SET name = ? WHERE id = 1", ("a" * 1_000_000,))
    child = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA cache_size=4")
db.execute("BEGIN IMMEDIATE")
db.execute("DELETE FROM operation_receipts")
db.execute("UPDATE portfolios SET name = ? WHERE id = 1", ("b" * 1_100_000,))
os._exit(19)
"""
    assert subprocess.run([sys.executable, "-B", "-c", child, str(managed)], timeout=15).returncode == 19
    with pytest.raises(TransactionError) as rejected:
        execute(engine, original)
    assert_failure(rejected, "recovery_required", "not_started")
    with pytest.raises(TransactionError) as unavailable:
        lookup(engine, original)
    assert_failure(unavailable, "recovery_required", "unknown")
    maintenance.recover_database(managed.parent)
    assert context(managed) == original and lookup(engine, original).effect_id == 1

    replacement = create_v1(tmp_path / "other")
    with closing(lifecycle.get_connection(replacement)) as db, db:
        db.execute("INSERT INTO portfolios VALUES (1, 'Other', 'USD')")
    maintenance.migrate_database(replacement.parent)
    os.replace(replacement, managed)
    assert context(managed).database_id != original.database_id
    for action in (execute, lookup):
        with pytest.raises(TransactionError, match="stale_context"):
            action(engine, original)
    assert counts(managed) == (0, 0)
