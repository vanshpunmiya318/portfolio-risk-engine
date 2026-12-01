"""Trusted C1 commands against disposable managed images."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from managed_fixtures import create_v1
from riskengine.db import application_transactions as transactions, lifecycle, maintenance
from riskengine.db.application_transactions import Transaction, TransactionError, TransactionExecutor
from riskengine.db.application_writes import ApplicationWrites
from riskengine.db.cash_commands import CASH_DEPOSIT
from riskengine.db.catalog_commands import MAX_CATALOG_ID, InstrumentCreate
from riskengine.db.catalog_receipts import CatalogBinding, CatalogExecutor, CatalogResult
from riskengine.db.connection import get_connection
from riskengine.db.maintenance_lock import application_database_ownership, pending_path
from riskengine.db.operation_receipts import DurableExecutor
from riskengine.db.schema.loader import create_schema


FIELDS = dict(venue_mic="XNAS", display_symbol="Ab.c", name=" Café ", asset_type="common_stock",
              currency="USD", sector=None, listing_reference=" exchange ")
COMMAND = InstrumentCreate.from_fields(FIELDS)
CANONICAL = ('["riskengine.catalog",1,"instrument_create","XNAS","Ab.c","AB.C"," Caf\u00e9 ",'
             '"common_stock","USD",null," exchange "]').encode("utf-8")
TABLES = ("instruments", "instrument_listings", "instrument_catalog_receipts")


def read(path, sql, args=()):
    with closing(get_connection(path, read_only=True)) as db:
        return db.execute(sql, args).fetchall()


def seed(path, sql, args=()):
    with closing(get_connection(path)) as db, db:
        db.execute(sql, args)


def target(path, *, authorized=True, mode="override", permission=lambda: True, identity=None):
    writes = ApplicationWrites(path, mode, protected=authorized, data_root=str(path.parent))
    return CatalogExecutor(writes, file_identity=identity or ApplicationWrites._identity(path),
                           reauthorize=permission)


def binding(path, number=1):
    with closing(get_connection(path, read_only=True)) as db:
        return CatalogBinding(lifecycle.read_database_metadata(db), number.to_bytes(16, "big"))


def counts(path):
    return tuple(read(path, f"SELECT COUNT(*) FROM {table}")[0][0] for table in TABLES)


@pytest.fixture
def path(tmp_path):
    return lifecycle.create_database(tmp_path / "managed")


def test_canonical_golden():
    assert COMMAND.canonical_bytes() == CANONICAL
    assert COMMAND.fingerprint() == sha256(CANONICAL).digest()
    assert COMMAND.fingerprint().hex() == "9ecbacab2acf5a07fd4dd7bb25c09386085cc5c3a58ecaa098b18fa4439e3d9f"
    alternate = InstrumentCreate.from_fields(FIELDS | {"name": 'Quoted "Name"', "sector": "Tech", "asset_type": "etf"})
    literal = (b'["riskengine.catalog",1,"instrument_create","XNAS","Ab.c","AB.C","Quoted \\"Name\\"",'
               b'"etf","USD","Tech"," exchange "]')
    assert alternate.canonical_bytes() == literal
    assert alternate.fingerprint() == sha256(literal).digest()
    assert alternate.fingerprint().hex() == "578d1dd8e86fcf83d298267ea281d8ea48eb7e176000bf7f493b7a93a1052c07"
    assert InstrumentCreate.from_fields({k: v for k, v in FIELDS.items() if k != "sector"}) == COMMAND


@pytest.mark.parametrize(("field", "value"), [
    ("venue_mic", "XNYS"), ("display_symbol", "AB.C"), ("display_symbol", "AB.D"),
    ("name", "Café"), ("name", " Cafe\u0301 "), ("asset_type", "etf"),
    ("sector", "Tech"), ("listing_reference", "exchange"),
])
def test_effect_fields_change_fingerprint(field, value):
    assert replace(COMMAND, **{field: value}).fingerprint() != COMMAND.fingerprint()


@pytest.mark.parametrize(("field", "invalid"), [
    ("venue_mic", "xnas"), ("venue_mic", []), ("asset_type", "stock"), ("currency", "EUR"),
    ("display_symbol", ""), ("display_symbol", "-ABC"), ("display_symbol", " ABC"), ("display_symbol", "Å"),
    ("display_symbol", "A"*33), ("display_symbol", "A_B"), ("display_symbol", True),
    ("name", ""), ("name", " "), ("name", "a\x00b"), ("name", "a\ud800"), ("name", "a\n"), ("name", "x"*257),
    ("sector", ""), ("sector", " \u2003 "), ("sector", False), ("sector", "x"*129), ("sector", "a\x7f"),
    ("listing_reference", None), ("listing_reference", "\u2003"), ("listing_reference", "x"*2049),
    ("listing_reference", "a\u0085b"), ("listing_reference", "x\udfff"),
    ("instrument_id", 4), ("ticker", "ABC"), ("identity_status", "verified"),
    ("primary_source", "tiingo"), ("verification_reference", "fake"), ("listing_symbol_key", "ABC"),
])
def test_invalid_fields(field, invalid):
    with pytest.raises(ValueError):
        InstrumentCreate.from_fields(FIELDS | {field: invalid})


def test_required_fields_and_limits():
    for field in FIELDS.keys() - {"sector"}:
        with pytest.raises(ValueError):
            InstrumentCreate.from_fields({k: v for k, v in FIELDS.items() if k != field})
    with pytest.raises(ValueError):
        InstrumentCreate.from_fields([])
    assert replace(COMMAND, name="é"*256, sector="é"*128, display_symbol="A"*32,
                   listing_reference="é"*2048).canonical_bytes()


def test_fresh_create_cross_venue_exact_and_replay(path):
    executor = target(path)
    first = binding(path)
    assert executor.lookup(binding=first) is None
    assert executor.execute(COMMAND, binding=first) == CatalogResult("committed", 1)
    etf = replace(COMMAND, venue_mic="XNYS", asset_type="etf", sector=" Technology ")
    assert executor.execute(etf, binding=binding(path, 2)) == CatalogResult("committed", 2)
    assert read(path, "SELECT * FROM instruments ORDER BY id") == [
        (1, "XNAS:AB.C", " Café ", "common_stock", "USD", None, None, "manual"),
        (2, "XNYS:AB.C", " Café ", "etf", "USD", " Technology ", None, "manual"),
    ]
    assert read(path, "SELECT * FROM instrument_listings ORDER BY instrument_id") == [
        (1, "XNAS", "Ab.c", "AB.C", " exchange ", "user_supplied", None),
        (2, "XNYS", "Ab.c", "AB.C", " exchange ", "user_supplied", None),
    ]
    receipts = read(path, "SELECT * FROM instrument_catalog_receipts ORDER BY instrument_id")
    assert receipts == [(*b.key, c.fingerprint(), 1, "instrument_create", i)
                        for i, b, c in ((1, first, COMMAND), (2, binding(path, 2), etf))]
    assert executor.execute(COMMAND, binding=first) == executor.lookup(binding=first)
    other = binding(path, 3)
    assert executor.execute(COMMAND, binding=other) == CatalogResult("already_exists_exact", 1)
    assert executor.lookup(binding=other) is None
    with pytest.raises(TransactionError, match="listing_conflict"):
        executor.execute(replace(COMMAND, display_symbol="AB.C"), binding=other)
    with pytest.raises(TransactionError, match="operation_conflict"):
        executor.execute(etf, binding=first)
    assert counts(path) == (2, 2, 2)
    for table in ("cash_flows", "transactions", "portfolios", "prices", "corporate_actions",
                  "corporate_action_coverage", "operation_receipts", "instrument_provider_mappings"):
        assert read(path, f"SELECT * FROM {table}") == []
    with closing(get_connection(path, read_only=True)) as db:
        lifecycle.validate_v3_image(db)


def test_matching_replay_precedes_mutable_listing_checks(path):
    executor = target(path)
    first = binding(path)
    executor.execute(COMMAND, binding=first)
    seed(path, "UPDATE instruments SET name='Changed' WHERE id=1")
    seed(path, "UPDATE instrument_listings SET identity_status='verified', verification_reference='Fixture' WHERE instrument_id=1")
    assert executor.execute(COMMAND, binding=first) == CatalogResult("committed", 1)
    with pytest.raises(TransactionError, match="listing_conflict"):
        executor.execute(COMMAND, binding=binding(path, 2))
    assert counts(path) == (1, 1, 1)


def inherited(path, identity, ticker):
    seed(path, "INSERT INTO instruments VALUES (?, ?, 'Inherited', 'unusual', 'CAD', NULL, 'test', 'inherited_unknown')",
         (identity, ticker))


@pytest.mark.parametrize("ticker", ["ab.c", " AB.C ", "\tAb.C\r"])
def test_inherited_name_and_provider_do_not_resolve_ambiguity(path, ticker):
    inherited(path, -5, ticker)
    original = path.read_bytes()
    with pytest.raises(TransactionError, match="inherited_identity_ambiguous"):
        target(path).execute(COMMAND, binding=binding(path))
    assert path.read_bytes() == original


@pytest.mark.parametrize(("entries", "effect", "ticker"), [
    ([(-7, "Other"), (0, "Zero")], 1, "XNAS:AB.C"),
    ([(40, " xNas:ab.c ")], 41, "XNAS:AB.C:I41"),
    ([(39, " xNas:ab.c "), (38, "XNAS:AB.C:I42"), (40, "xnas:ab.c:i42:n1"), (41, "OTHER")],
     42, "XNAS:AB.C:I42:N2"),
    ([(MAX_CATALOG_ID - 1, "Other")], MAX_CATALOG_ID, "XNAS:AB.C"),
])
def test_stable_allocation(path, entries, effect, ticker):
    for identity, key in entries:
        inherited(path, identity, key)
    assert target(path).execute(COMMAND, binding=binding(path)).instrument_id == effect
    assert read(path, "SELECT ticker FROM instruments WHERE id=?", (effect,)) == [(ticker,)]
    assert read(path, "SELECT id, ticker FROM instruments WHERE catalog_origin='inherited_unknown' ORDER BY id") == sorted(entries)


@pytest.mark.parametrize("highest", [MAX_CATALOG_ID, 2**63-1])
def test_allocation_overflow_is_controlled(path, highest):
    inherited(path, highest, "Other")
    with pytest.raises(TransactionError, match="instrument_id_exhausted") as error:
        target(path).execute(COMMAND, binding=binding(path))
    assert error.value.outcome == "rolled_back"
    assert counts(path) == (1, 0, 0)


def test_concurrent_duplicate_attempts(path):
    executor = target(path)
    bindings = [binding(path, 1), binding(path, 2)]
    with application_database_ownership(path), ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda op: executor.execute(COMMAND, binding=op), bindings))
    assert {item.status for item in results} == {"committed", "already_exists_exact"}
    assert {item.instrument_id for item in results} == {1}
    assert counts(path) == (1, 1, 1)


@pytest.mark.parametrize("boundary", [
    "before_instrument", "after_instrument", "during_listing", "after_listing",
    "during_receipt", "before_commit",
])
def test_failures_roll_back_all_records(path, monkeypatch, boundary):
    executor = target(path)
    op = binding(path)
    execute = Transaction.execute

    def inject(tx, sql, parameters=()):
        if ((boundary == "before_instrument" and sql == transactions.INSERT_CATALOG_INSTRUMENT)
                or (boundary == "during_listing" and sql == transactions.INSERT_CATALOG_LISTING)
                or (boundary == "during_receipt" and sql == transactions.INSERT_CATALOG_RECEIPT)):
            if boundary == "before_instrument":
                raise OSError("injected")
            # Break the FK from inside SQLite at the intended statement.
            index = 0 if boundary == "during_listing" else 3
            parameters = tuple(99 if i == index else value for i, value in enumerate(parameters))
        rows = execute(tx, sql, parameters)
        if ((boundary == "after_instrument" and sql == transactions.INSERT_CATALOG_INSTRUMENT)
                or (boundary == "after_listing" and sql == transactions.INSERT_CATALOG_LISTING)):
            raise OSError("injected")
        return rows

    def before_commit(value):
        raise OSError("injected before commit")

    with monkeypatch.context() as patch:
        if boundary == "before_commit":
            patch.setattr(transactions, "_validate_result", before_commit)
        else:
            patch.setattr(Transaction, "execute", inject)
        with pytest.raises(TransactionError) as error:
            executor.execute(COMMAND, binding=op)
        assert error.value.outcome == "rolled_back"
    assert counts(path) == (0, 0, 0)
    assert executor.lookup(binding=op) is None
    assert executor.execute(COMMAND, binding=op) == CatalogResult("committed", 1)


def test_acknowledgement_failure_is_reconciled(path, monkeypatch):
    executor = target(path)
    op = binding(path)
    connect = ApplicationWrites._connect_catalog

    @contextmanager
    def lost_ack(writes, identity):
        with connect(writes, identity) as db:
            yield db
        raise OSError("lost acknowledgement after commit")

    with monkeypatch.context() as patch:
        patch.setattr(ApplicationWrites, "_connect_catalog", lost_ack)
        with pytest.raises(TransactionError) as error:
            executor.execute(COMMAND, binding=op)
        assert error.value.outcome == "committed" and error.value.reason == "cleanup_failure"
    assert executor.lookup(binding=op) == CatalogResult("committed", 1)
    assert executor.execute(COMMAND, binding=op) == CatalogResult("committed", 1)
    assert counts(path) == (1, 1, 1)


@pytest.mark.parametrize("version", [0, 1, 2, 4, 3])
def test_wrong_schema_or_invalid_v3_image(path, tmp_path, version):
    if version == 0:
        folder = tmp_path / "legacy"
        folder.mkdir()
        path = folder / "portfolio.db"
        create_schema(path)
    elif version == 1:
        path = create_v1(tmp_path / "v1")
    elif version == 2:
        path = lifecycle.create_database(tmp_path / "v2", schema=2)
    elif version == 4:
        seed(path, "PRAGMA user_version=4")
    else:
        seed(path, "INSERT INTO instruments VALUES (5, 'XNAS:Bad', 'Broken', 'etf', 'USD', NULL, NULL, 'manual')")
    executor = target(path)
    op = CatalogBinding(lifecycle.DatabaseMetadata(b"d"*16, b"e"*16), b"o"*16)
    before = path.read_bytes()
    with pytest.raises(TransactionError, match="authorization_denied") as error:
        executor.execute(COMMAND, binding=op)
    assert error.value.outcome == "not_started"
    with pytest.raises(TransactionError, match="lookup_unavailable"):
        executor.lookup(binding=op)
    assert path.read_bytes() == before


def test_authorization_and_binding_are_independent(path):
    op = binding(path)
    for executor in (target(path, authorized=False), target(path, mode="demo"),
                     target(path, mode="historical"), target(path, permission=lambda: False),
                     target(path, identity=(0, 1))):
        with pytest.raises(TransactionError):
            executor.execute(COMMAND, binding=op)
        with pytest.raises(TransactionError):
            executor.lookup(binding=op)
    for metadata in (replace(op.metadata, database_id=b"d"*16), replace(op.metadata, active_write_epoch=b"e"*16)):
        stale = replace(op, metadata=metadata)
        with pytest.raises(TransactionError, match="stale_context"):
            target(path).execute(COMMAND, binding=stale)
        with pytest.raises(TransactionError, match="stale_context"):
            target(path).lookup(binding=stale)
    for token in (None, bytes(16), b"x", bytearray(b"x"*16), "x"*16):
        with pytest.raises(ValueError):
            replace(op, operation_id=token)
    with pytest.raises(ValueError):
        replace(op, domain="riskengine.operation")
    assert counts(path) == (0, 0, 0)


def test_bundled_target_is_ineligible(path):
    bundled = Path(__file__).resolve().parents[1] / "data" / "demo_portfolio.db"
    before = bundled.read_bytes()
    executor = target(bundled)
    with pytest.raises(TransactionError, match="authorization_denied"):
        executor.execute(COMMAND, binding=binding(path))
    with pytest.raises(TransactionError, match="lookup_unavailable"):
        executor.lookup(binding=binding(path))
    assert bundled.read_bytes() == before


def test_v2_wal_rejected_before_sqlite_opens_it(tmp_path):
    path = lifecycle.create_database(tmp_path / "older", schema=2)
    op = binding(path)
    with closing(get_connection(path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    before = sorted(path.parent.iterdir())
    executor = target(path)
    with pytest.raises(TransactionError, match="authorization_denied"):
        executor.execute(COMMAND, binding=op)
    with pytest.raises(TransactionError, match="lookup_unavailable"):
        executor.lookup(binding=op)
    after = sorted(path.parent.iterdir())
    assert set(after) - set(before) <= {path.parent / ".portfolio-access.lock"}


@pytest.mark.parametrize("artifact", ["marker", "-shm", "-wal", "-journal"])
def test_sidecars_and_pending_maintenance_are_preserved(path, artifact):
    op = binding(path)
    target_file = pending_path(path) if artifact == "marker" else path.with_name(path.name + artifact)
    target_file.write_bytes(b"preserve")
    before = path.read_bytes()
    with pytest.raises(TransactionError):
        target(path).execute(COMMAND, binding=op)
    with pytest.raises(TransactionError):
        target(path).lookup(binding=op)
    assert target_file.read_bytes() == b"preserve"
    assert path.read_bytes() == before


def test_hot_journal_is_not_recovered_by_catalog_grant(path):
    seed(path, "INSERT INTO portfolios VALUES (1, ?, 'USD')", ("a" * 1_000_000,))
    executor = target(path)
    op = binding(path)
    script = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA cache_size=4')
db.execute('BEGIN IMMEDIATE')
db.execute('UPDATE portfolios SET name=? WHERE id=1', ('b' * 1_100_000,))
os._exit(19)
"""
    assert subprocess.run([sys.executable, "-B", "-c", script, str(path)], timeout=20).returncode == 19
    journal = path.with_name(path.name + "-journal")
    evidence = path.read_bytes(), journal.read_bytes()
    assert len(evidence[1]) > 512
    with pytest.raises(TransactionError, match="recovery_required"):
        executor.execute(COMMAND, binding=op)
    with pytest.raises(TransactionError, match="recovery_required"):
        executor.lookup(binding=op)
    assert (path.read_bytes(), journal.read_bytes()) == evidence


@pytest.mark.parametrize("sql", [
    "UPDATE instruments SET name='Changed'",
    "DELETE FROM instrument_listings",
    "DELETE FROM instrument_catalog_receipts",
    "UPDATE portfolios SET name='Changed'",
    "INSERT INTO cash_flows VALUES (1,1,'2026-01-01','DEPOSIT',1,'USD','test')",
    "DELETE FROM transactions", "DELETE FROM prices", "DELETE FROM corporate_actions",
    "DELETE FROM corporate_action_coverage", "DELETE FROM operation_receipts",
    "DELETE FROM instrument_provider_mappings", "UPDATE database_metadata SET singleton=1",
    "CREATE TABLE unexpected (id INTEGER)", "INSERT INTO instruments VALUES (10,'NEW','New','etf','USD',NULL,NULL,'manual')",
])
def test_catalog_authorizer_denies_unapproved_statements(path, sql):
    writes = ApplicationWrites(path, "override", protected=True, data_root=str(path.parent))
    executor = TransactionExecutor(writes)
    before = path.read_bytes()
    with pytest.raises(TransactionError, match="forbidden_sql"):
        executor._run_granted(lambda tx: tx.execute(sql), lambda: writes._connect_catalog(writes._identity(path)),
                              catalog_only=True)
    assert path.read_bytes() == before


def test_catalog_and_financial_namespaces_and_grants_are_independent(path):
    seed(path, "INSERT INTO portfolios VALUES (1, 'Cash', 'USD')")
    op = binding(path)
    catalog = target(path)
    writes = ApplicationWrites(path, "override", protected=True, data_root=str(path.parent))
    identity = writes._identity(path)
    financial = DurableExecutor(writes, file_identity=identity)
    money_scope = dict(expected=op.metadata, portfolio_id=1, operation_id=op.operation_id)
    assert financial.lookup(**money_scope) is None
    cash = financial.execute(CASH_DEPOSIT, **money_scope, values={"date": "2026-01-01", "amount": "100"})
    assert catalog.lookup(binding=op) is None
    catalog_result = catalog.execute(COMMAND, binding=op)
    assert catalog.lookup(binding=op) == catalog_result
    assert financial.lookup(**money_scope) == cash
    catalog_only = binding(path, 9)
    catalog.execute(replace(COMMAND, venue_mic="ARCX"), binding=catalog_only)
    assert financial.lookup(**(money_scope | {"operation_id": catalog_only.operation_id})) is None
    with pytest.raises(TransactionError, match="forbidden_sql"):
        TransactionExecutor(writes)._run_granted(
            lambda tx: tx.execute(transactions.INSERT_CATALOG_INSTRUMENT, (5, "NEW", "New", "etf", "USD", None)),
            lambda: writes._connect_receipts(identity), receipt_only=True,
        )
    assert counts(path) == (2, 2, 2)
    assert len(read(path, "SELECT * FROM cash_flows")) == 1


def test_catalog_lifecycle_and_both_domain_epoch_fencing(path, tmp_path, monkeypatch):
    original = binding(path)
    executor = target(path)
    executor.execute(COMMAND, binding=original)
    seed(path, "INSERT INTO portfolios VALUES (1, 'Cash', 'USD')")
    writes = ApplicationWrites(path, "override", protected=True, data_root=str(path.parent))
    DurableExecutor(writes, file_identity=writes._identity(path)).execute(
        CASH_DEPOSIT, expected=original.metadata, portfolio_id=1, operation_id=original.operation_id,
        values={"date": "2026-01-01", "amount": "10"},
    )
    seed(path, "UPDATE operation_receipts SET write_epoch=?", (b"f"*16,))
    seed(path, "INSERT INTO instrument_catalog_receipts VALUES (?, ?, ?, 1, 'instrument_create', 1)",
         (b"c"*16, b"o"*16, COMMAND.fingerprint()))
    rows = {t: read(path, f"SELECT * FROM {t} ORDER BY 1,2") for t in (*TABLES, "operation_receipts")}
    source = path.read_bytes()
    bundle = maintenance.create_backup(path.parent)
    assert maintenance.verify_backup(bundle).schema_version == 3
    adopted = lifecycle.adopt_database(path, tmp_path / "adopted", schema=3)
    assert path.read_bytes() == source
    assert binding(adopted).metadata.database_id != original.metadata.database_id
    candidates = iter([b"f"*16, b"c"*16, b"n"*16])
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "uuid4", lambda: SimpleNamespace(bytes=next(candidates)))
        maintenance.restore_backup(bundle, path.parent)
    restored = binding(path)
    assert restored.metadata.database_id == original.metadata.database_id
    assert restored.metadata.active_write_epoch == b"n"*16
    for copy in (path, adopted):
        assert binding(copy).metadata.active_write_epoch not in (b"f"*16, b"c"*16, original.metadata.active_write_epoch)
        for table, expected in rows.items():
            assert read(copy, f"SELECT * FROM {table} ORDER BY 1,2") == expected
        current = target(copy)
        with pytest.raises(TransactionError, match="stale_context"):
            current.lookup(binding=original)
        with pytest.raises(TransactionError, match="stale_context"):
            current.execute(COMMAND, binding=original)
        assert current.lookup(binding=binding(copy)) is None

    older = lifecycle.create_database(tmp_path / "older", schema=2)
    displaced = path.read_bytes()
    result = maintenance.restore_backup(maintenance.create_backup(older.parent), path.parent, upgrade_to_v3=True)
    assert counts(path) == (0, 0, 0)
    with ZipFile(result.preserved) as archive:
        assert archive.read("portfolio.db") == displaced
    assert maintenance.verify_backup(result.preserved).schema_version == 3
    with pytest.raises(TransactionError, match="stale_context"):
        target(path).execute(COMMAND, binding=restored)
