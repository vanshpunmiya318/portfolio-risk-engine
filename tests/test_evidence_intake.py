from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date, timedelta
import hashlib
import json
import sqlite3
import subprocess
import sys
from statistics import median
from threading import Barrier, Event, Lock, get_ident
from time import perf_counter

import pytest

from riskengine.db import evidence_intake as intake, lifecycle, maintenance, maintenance_lock
from riskengine.db.application_writes import ApplicationWrites
from riskengine.db.connection import get_connection
from riskengine.db.evidence_intake import EvidenceIntakeError, open_synthetic_intake
from test_database_private_v4 import v3
from test_database_private_v5 import CONTRACT, fixture_request
from test_public_v5 import compare, managed_v4, validate
from test_public_v4 import xle


SPLIT = ["split", "1", "2025-12-05", "split", None, "1", "2"]
TABLES = (
    "evidence_contract_versions", "evidence_listing_versions", "evidence_mapping_versions",
    "evidence_event_versions", "evidence_observations", "evidence_observation_events",
    "evidence_intake_receipts",
)


def body(context, op=1, rev=0, key=None, events=None):
    return {
        "database_id": context.database_id.hex(), "write_epoch": context.active_write_epoch.hex(),
        "operation_id": f"{op:032x}", "expected_revision": rev,
        "contract": list(CONTRACT), "listing": [2, "S1", "L", "1", "XNAS", "USD", "etf", "2025-01-01", "2025-12-31"],
        "mapping": ["synthetic", "1", "PL", "Fix", "FIX", "2025-01-01", "2025-12-31", "verified", True],
        "observation": [key or f"obs-{op}", "2025-01-01", "2025-12-31", "2025-12-05T13:00:00.000000Z",
                        "partial", "synthetic", None, None, False, False, False],
        "events": [SPLIT.copy()] if events is None else events,
    }


def encode(value):
    return json.dumps(value, separators=(",", ":")).encode()


def submit(authority, *args, **kwargs):
    return authority.submit(encode(body(authority.context, *args, **kwargs)))


def expect(reason, call, *args):
    with pytest.raises(EvidenceIntakeError) as error:
        call(*args)
    assert error.value.reason == reason


@pytest.fixture
def managed(v3, tmp_path):
    path = managed_v4(v3, tmp_path)
    maintenance.migrate_database(path.parent, to_version=5)
    return path


def persisted(path):
    with closing(get_connection(path, read_only=True)) as db:
        return {table: db.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall() for table in TABLES}


def test_authority_and_physical_fencing(managed, tmp_path):
    before = managed.read_bytes()
    expect("stale_context", lambda: open_synthetic_intake(managed.parent).__enter__())
    old_path = tmp_path / "initial.db"
    replacement = tmp_path / "replacement.db"
    replacement.write_bytes(before)
    with open_synthetic_intake(managed.parent, authorize=True) as cap:
        value = body(cap.context)
        for name in ("database_id", "write_epoch"):
            wrong = dict(value, **{name: "fb" * 16})
            expect("stale_context", cap.submit, encode(wrong))
        assert managed.read_bytes() == before
        managed.rename(old_path)
        replacement.replace(managed)
        expect("stale_context", cap.submit, encode(value))
        expect("stale_context", cap.lookup, cap.context, bytes.fromhex(value["operation_id"]))
    expect("stale_context", cap.submit, encode(value))
    older = lifecycle.create_database(tmp_path / "older", schema=4)
    expect("stale_context", lambda: open_synthetic_intake(older.parent, authorize=True).__enter__())
    assert before == managed.read_bytes() == old_path.read_bytes()


def test_wrong_thread_cannot_submit_or_lookup(managed):
    before = managed.read_bytes()
    with open_synthetic_intake(managed.parent, authorize=True) as cap, ThreadPoolExecutor(1) as worker:
        raw = encode(body(cap.context))
        operation = (1).to_bytes(16, "big")
        worker.submit(expect, "stale_context", cap.submit, raw).result(timeout=10)
        worker.submit(expect, "stale_context", cap.lookup, cap.context, operation).result(timeout=10)
        assert managed.read_bytes() == before
        assert cap.lookup(cap.context, operation) is None
        assert cap.submit(raw).revision == 1


def test_exceptional_exit_revokes_both_operations(managed):
    with pytest.raises(RuntimeError, match="caller failed"):
        with open_synthetic_intake(managed.parent, authorize=True) as cap:
            raw = encode(body(cap.context))
            raise RuntimeError("caller failed")
    operation = (1).to_bytes(16, "big")
    expect("stale_context", cap.submit, raw)
    expect("stale_context", cap.lookup, cap.context, operation)
    with open_synthetic_intake(managed.parent, authorize=True) as renewed:
        assert renewed.lookup(renewed.context, operation) is None
        assert renewed.submit(raw).revision == 1


def test_exact_raw_request_ceiling(managed):
    ceiling = 256 * 1024
    with open_synthetic_intake(managed.parent, authorize=True) as cap:
        raw = encode(body(cap.context))
        before = managed.read_bytes()
        expect("resource_limit", cap.submit, raw.ljust(ceiling + 1))
        assert managed.read_bytes() == before
        assert cap.submit(raw.ljust(ceiling)).revision == 1
    assert validate(managed) == 1


@pytest.mark.parametrize("hold_until_busy", [True, False], ids=["busy", "released"])
def test_concurrent_first_use_ownership(tmp_path, monkeypatch, hold_until_busy):
    path = lifecycle.create_database(tmp_path / "fresh", schema=5)
    with closing(get_connection(path)) as db, db:
        db.execute("INSERT INTO instruments VALUES (2,'Fixture','Fixture','etf','USD',NULL,NULL,'inherited_unknown')")
    lock = path.with_name(".portfolio-access.lock")
    before = path.read_bytes()
    assert not lock.exists()
    publish = lifecycle._publish
    connect = sqlite3.connect
    publication = Barrier(2, timeout=10)
    holding, attempted, finished = Event(), Event(), Event()
    guard = Lock()
    holders = set()
    published = {}

    def synchronize(temporary, destination):
        if destination != lock:
            return publish(temporary, destination)
        publication.wait()
        try:
            publish(temporary, destination)
        except FileExistsError:
            assert holding.wait(10), "publisher never acquired ownership"
            raise
        metadata = lock.stat()
        published.update(thread=get_ident(), identity=(metadata.st_dev, metadata.st_ino), contents=lock.read_bytes())

    def trace_connect(database, *args, **kwargs):
        db = connect(database, *args, **kwargs)
        if isinstance(database, str) and database == lock.as_uri() + "?mode=rw" and get_ident() != published["thread"]:
            db.set_trace_callback(lambda sql: attempted.set() if sql == "BEGIN EXCLUSIVE" else None)
        return db

    def acquire():
        try:
            with open_synthetic_intake(path.parent, authorize=True):
                with guard:
                    assert not holders
                    holders.add(get_ident())
                try:
                    if get_ident() == published["thread"]:
                        holding.set()
                        assert (finished if hold_until_busy else attempted).wait(10)
                finally:
                    with guard:
                        holders.remove(get_ident())
            return "admitted"
        except EvidenceIntakeError as error:
            return error.reason
        finally:
            if get_ident() != published.get("thread"):
                finished.set()

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "_publish", synchronize)
        patch.setattr(sqlite3, "connect", trace_connect)
        with ThreadPoolExecutor(2) as workers:
            operations = [workers.submit(acquire) for _ in range(2)]
            assert sorted(operation.result(timeout=20) for operation in operations) == (
                ["admitted", "busy"] if hold_until_busy else ["admitted", "admitted"]
            )
    assert attempted.is_set()
    assert ApplicationWrites._identity(lock) == published["identity"]
    assert lock.read_bytes() == published["contents"]
    assert path.read_bytes() == before
    assert not list(path.parent.glob(".portfolio-setup-*"))
    assert not maintenance_lock.sidecars(lock)
    with open_synthetic_intake(path.parent, authorize=True) as cap:
        assert cap.lookup(cap.context, (1).to_bytes(16, "big")) is None
        assert submit(cap, events=[]).revision == 1
    assert validate(path) == 1


@pytest.mark.parametrize("fault", ["missing", "invalid", "filesystem"])
def test_first_use_publication_faults_fail_closed(tmp_path, monkeypatch, fault):
    path = lifecycle.create_database(tmp_path / "fresh", schema=5)
    lock = path.with_name(".portfolio-access.lock")
    before = path.read_bytes()

    def reject(temporary, destination):
        assert destination == lock
        if fault == "filesystem":
            raise PermissionError("fixture publication denied")
        if fault == "invalid":
            with closing(sqlite3.connect(destination)) as db:
                db.execute("PRAGMA application_id=1")
        raise FileExistsError("fixture lost publication")

    monkeypatch.setattr(lifecycle, "_publish", reject)
    error, match = {
        "missing": (lifecycle.DatabaseLifecycleError, "Another operation created"),
        "invalid": (maintenance_lock.MaintenanceError, "Unrecognized ownership"),
        "filesystem": (PermissionError, "fixture publication denied"),
    }[fault]
    with pytest.raises(error, match=match) as raised:
        with open_synthetic_intake(path.parent, authorize=True):
            pytest.fail("invalid lock was admitted")
    assert not isinstance(raised.value, EvidenceIntakeError)
    assert path.read_bytes() == before
    assert not list(path.parent.glob(".portfolio-setup-*"))
    if fault == "invalid":
        with closing(get_connection(lock, read_only=True)) as db:
            assert db.execute("PRAGMA application_id").fetchone() == (1,)
    else:
        assert not lock.exists()


def test_changed_ownership_identity_is_rejected(tmp_path, monkeypatch):
    path = lifecycle.create_database(tmp_path / "fresh", schema=5)
    with open_synthetic_intake(path.parent, authorize=True):
        pass
    lock = path.with_name(".portfolio-access.lock")
    archived = lock.with_name("previous-lock.db")
    original = lock.read_bytes()
    before = path.read_bytes()
    connect = sqlite3.connect

    def replace_before_open(database, *args, **kwargs):
        if database == lock.as_uri() + "?mode=rw":
            lock.rename(archived)
            lock.write_bytes(original)
        return connect(database, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", replace_before_open)
        with pytest.raises(maintenance_lock.MaintenanceError, match="changed while opening"):
            with open_synthetic_intake(path.parent, authorize=True):
                pytest.fail("replacement lock was admitted")
    assert lock.read_bytes() == archived.read_bytes() == original
    assert path.read_bytes() == before
    with open_synthetic_intake(path.parent, authorize=True):
        pass


def test_ownership_published_after_initial_absence_check(tmp_path, monkeypatch):
    path = lifecycle.create_database(tmp_path / "fresh", schema=5)
    lock = path.with_name(".portfolio-access.lock")
    original_exists = maintenance_lock.exists
    published = []

    def publish_after_check(candidate):
        if candidate == lock and not published:
            assert not original_exists(lock)
            with closing(sqlite3.connect(lock, isolation_level=None)) as db:
                db.execute(f"PRAGMA application_id={maintenance_lock.LOCK_APPLICATION_ID}")
            published.append(lock.read_bytes())
            return False
        return original_exists(candidate)

    monkeypatch.setattr(maintenance_lock, "exists", publish_after_check)
    with open_synthetic_intake(path.parent, authorize=True):
        assert lock.read_bytes() == published[0]
    assert not list(path.parent.glob(".portfolio-setup-*"))


def test_replay_revision_immutable_reuse_and_independent_hash(managed):
    original = managed.read_bytes()
    with open_synthetic_intake(managed.parent, authorize=True) as cap:
        first = body(cap.context)
        empty = cap.lookup(cap.context, (1).to_bytes(16, "big"))
        assert empty is None
        result = cap.submit(encode(first))
        assert result.observation_id == result.revision == 1
        assert submit(cap, 2, 1).revision == 2
        assert cap.lookup(cap.context, (1).to_bytes(16, "big")) == result
        equivalent = body(cap.context)
        equivalent["events"][0][-2:] = ["1.000", "20e-1"]
        assert cap.submit(encode(equivalent)) == result
        for field, index, new in (
            ("contract", 2, "2"), ("listing", 1, "other"), ("mapping", 3, "Alias"),
            ("observation", 1, "2025-01-02"), ("observation", 5, "provider"),
            ("observation", 8, True), ("events", 0, ["split", "1", "2025-12-05", "split", "other", "1", "2"]),
        ):
            changed = body(cap.context)
            changed[field][index] = new
            expect("operation_conflict", cap.submit, encode(changed))
        expect("operation_conflict", cap.submit, encode(body(cap.context, rev=1)))
        divergent = body(cap.context)
        divergent["events"][0][-1] = "2.0000000000000000000000000001"
        assert float(divergent["events"][0][-1]) == 2.0
        expect("operation_conflict", cap.submit, encode(divergent))
        expect("stale_revision", submit, cap, 3, 0)
        expect("observation_key_conflict", submit, cap, 3, 2, "obs-1")
        expect("immutable_fact_conflict", submit, cap, 3, 2, None, divergent["events"])
        for field, index, value in (("listing", 1, "Other"), ("mapping", 2, "other"), ("contract", 2, "2")):
            changed = body(cap.context, 3, 2)
            changed[field][index] = value
            expect("malformed_evidence" if field == "contract" else "immutable_fact_conflict",
                   cap.submit, encode(changed))
        altered_contract = body(cap.context, 3, 2)
        altered_contract["contract"][-1] = 86400
        expect("immutable_fact_conflict", cap.submit, encode(altered_contract))
    rows = persisted(managed)
    assert [len(rows[table]) for table in TABLES] == [1, 1, 1, 1, 2, 2, 2]
    expected = hashlib.sha256(fixture_request(
        1, cap.context.active_write_epoch, (1).to_bytes(16, "big"), first["listing"], first["mapping"],
        first["observation"], (("split", "1", "2025-12-05", "split", None, ("1", "0"), ("2", "0")),),
    )).digest()
    assert rows[TABLES[-1]][0][4] == expected
    assert validate(managed) == 2 and xle(managed) == (5, 10, 500, 50)
    saved = managed.with_name("original.db")
    saved.write_bytes(original)
    compare(saved, managed, 4)


def test_resource_and_revision_limits(managed, monkeypatch):
    with open_synthetic_intake(managed.parent, authorize=True) as cap:
        expect("resource_limit", cap.submit, b" " * (256 * 1024 + 1))
        expect("resource_limit", cap.submit, b"[[[[]]]]")
        expect("malformed_evidence", cap.submit, b'{"x": 1, "x": 2}')
        expect("malformed_evidence", cap.submit, b"\xff")
        expect("resource_limit", submit, cap, 1, 0, None, [SPLIT] * 129)
        large_canonical = body(cap.context, key="é" * 50000)
        expect("resource_limit", cap.submit, json.dumps(large_canonical, ensure_ascii=False).encode())
        decimal = body(cap.context)
        decimal["events"][0][5] = "1" * 193
        expect("resource_limit", cap.submit, encode(decimal))
        invalid = body(cap.context)
        invalid["events"][0][5] = "+1"
        expect("malformed_evidence", cap.submit, encode(invalid))
        monkeypatch.setattr(intake, "_revision", lambda _: intake.MAX_REVISION)
        expect("revision_exhausted", submit, cap, 1, intake.MAX_REVISION)
    assert validate(managed) == 0


def test_explicit_lineage_and_nonqualifying_evidence(managed):
    predecessor = SPLIT.copy()
    cancelled = ["split", "2", "2025-12-05", "cancellation", "1", None, None]
    competing = ["split", "3", "2025-12-06", "unsupported", "1", None, None]
    with open_synthetic_intake(managed.parent, authorize=True) as cap:
        expect("malformed_evidence", submit, cap, 1, 0, None, [cancelled])
        first = submit(cap, 1, 0, None, [cancelled, predecessor])
        assert submit(cap, 1, 0, None, [predecessor, cancelled]) == first
        assert submit(cap, 2, 1, None, [predecessor, competing]).revision == 2
        provisional = body(cap.context, 3, 2, events=[])
        provisional["mapping"] = [*provisional["mapping"][:7], "verified", True]
        provisional["observation"][4:11] = ["unknown", "synthetic", None, None, True, True, True]
        assert cap.submit(encode(provisional)).revision == 3
        chain = [["long", str(i), "2025-12-05", "split", str(i - 1) if i else None, "1", "2"] for i in range(33)]
        expect("resource_limit", submit, cap, 4, 3, None, chain)
        assert submit(cap, 4, 3, None, chain[:32]).revision == 4
    assert validate(managed) == 4


@pytest.mark.parametrize("boundary", (*TABLES[:-1], "receipt-before", "receipt-after"))
def test_all_writes_roll_back(managed, monkeypatch, boundary):
    prior = persisted(managed)
    meta = maintenance._offline_metadata(managed)
    with open_synthetic_intake(managed.parent, authorize=True) as cap:
        if boundary.startswith("receipt"):
            original = intake._submit

            def fail(*args, **kwargs):
                if boundary == "receipt-before":
                    real_insert = intake._insert_facts

                    def fail_after_members(*inner):
                        real_insert(*inner)
                        raise OSError(boundary)

                    with monkeypatch.context() as patch:
                        patch.setattr(intake, "_insert_facts", fail_after_members)
                        original(*args, **kwargs)
                else:
                    original(*args, **kwargs)
                    raise OSError(boundary)

            monkeypatch.setattr(intake, "_submit", fail)
        else:
            original = intake._insert

            def fail(db, table, values):
                row = original(db, table, values)
                if table == boundary:
                    raise OSError(boundary)
                return row

            monkeypatch.setattr(intake, "_insert", fail)
        with pytest.raises(OSError, match=boundary):
            submit(cap)
    assert persisted(managed) == prior and maintenance._offline_metadata(managed) == meta
    assert validate(managed) == 0 and xle(managed) == (5, 10, 500, 50)


def test_busy_and_lost_acknowledgement_across_processes(managed, tmp_path):
    program = """
from pathlib import Path
import json,sys
from riskengine.db.evidence_intake import EvidenceIntakeError,open_synthetic_intake
try:
    with open_synthetic_intake(Path(sys.argv[1]),authorize=True) as cap:
        result=cap.submit(Path(sys.argv[2]).read_bytes())
        print(json.dumps([result.observation_id,result.revision]))
        if sys.argv[3]=='discard':
            sys.exit(19)
except EvidenceIntakeError as e:
    print(e.reason)
    sys.exit(20)
"""
    payload = tmp_path / "request.json"

    def child(mode):
        return subprocess.run([sys.executable, "-c", program, str(managed.parent), str(payload), mode],
                              capture_output=True, text=True, timeout=25)

    with open_synthetic_intake(managed.parent, authorize=True) as cap:
        payload.write_bytes(encode(body(cap.context)))
        waiting = child("compete")
        assert waiting.returncode == 20 and waiting.stdout.strip() == "busy", waiting.stderr
        with closing(get_connection(managed)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            expect("busy", submit, cap)
        assert cap.lookup(cap.context, (1).to_bytes(16, "big")) is None
    lost = child("discard")
    assert lost.returncode == 19, lost.stderr
    with open_synthetic_intake(managed.parent, authorize=True) as cap:
        assert submit(cap, 2, 1).revision == 2
        assert cap.lookup(cap.context, (1).to_bytes(16, "big")).revision == 1
        expect("stale_revision", submit, cap, 3, 1)
    retried = child("retry")
    assert retried.returncode == 0 and json.loads(retried.stdout) == [1, 1]
    assert validate(managed) == 2


@pytest.mark.parametrize("encoding", ("UTF-8", "UTF-16le", "UTF-16be"))
def test_encoding_restore_and_adoption_fencing(v3, tmp_path, encoding):
    path = managed_v4(v3, tmp_path, encoding)
    maintenance.migrate_database(path.parent, to_version=5)
    with open_synthetic_intake(path.parent, authorize=True) as cap:
        original = body(cap.context)
        assert cap.submit(encode(original)) == cap.submit(encode(original))
    old_receipts = persisted(path)[TABLES[-1]]
    archive = maintenance.create_backup(path.parent)
    assert maintenance.verify_backup(archive).schema_version == 5
    with open_synthetic_intake(path.parent, authorize=True) as cap:
        assert submit(cap, 2, 1).revision == 2
    maintenance.restore_backup(archive, path.parent)
    assert persisted(path)[TABLES[-1]] == old_receipts
    with open_synthetic_intake(path.parent, authorize=True) as fresh:
        expect("stale_context", fresh.submit, encode(original))
        assert fresh.lookup(fresh.context, (1).to_bytes(16, "big")) is None
        assert submit(fresh, 3, 1).revision == 2
    adopted = lifecycle.adopt_database(path, tmp_path / "fresh", schema=5)
    with open_synthetic_intake(adopted.parent, authorize=True) as fresh:
        expect("stale_context", fresh.submit, encode(original))
        assert submit(fresh, 4, 2).revision == 3
    assert validate(path) == 2 and validate(adopted) == 3
    assert xle(path) == xle(adopted) == (5, 10, 500, 50)
    with closing(get_connection(adopted, read_only=True)) as db:
        assert db.execute("PRAGMA encoding").fetchone() == (encoding,)
        epoch, operation, digest = db.execute(
            "SELECT write_epoch, operation_id, fingerprint FROM evidence_intake_receipts WHERE revision=1"
        ).fetchone()
    assert digest == hashlib.sha256(fixture_request(
        1, epoch, operation, original["listing"], original["mapping"], original["observation"],
        (("split", "1", "2025-12-05", "split", None, ("1", "0"), ("2", "0")),),
    )).digest()


def test_explicit_v5_and_intake_history_after_interrupted_restore(tmp_path, monkeypatch):
    path = lifecycle.create_database(tmp_path / "explicit", schema=5)
    # A disposable ordinary catalog fixture is the pre-existing instrument.
    with closing(get_connection(path)) as db, db:
        db.execute("INSERT INTO instruments VALUES (2,'Fixture','Fixture','etf','USD',NULL,NULL,'inherited_unknown')")
    with open_synthetic_intake(path.parent, authorize=True) as cap:
        assert submit(cap, events=[]).revision == 1
    archive = maintenance.create_backup(path.parent)
    original = maintenance._check_active_projection

    def interrupt(database, *args):
        if database == path:
            raise OSError("interrupt after installation")
        return original(database, *args)

    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "_check_active_projection", interrupt)
        with pytest.raises(OSError, match="interrupt after installation"):
            maintenance.restore_backup(archive, path.parent)
    with pytest.raises(maintenance.MaintenanceError, match="Unresolved database maintenance"):
        with open_synthetic_intake(path.parent, authorize=True):
            pytest.fail("pending replacement admitted")
    assert maintenance.check_active(path.parent) == path
    with open_synthetic_intake(path.parent, authorize=True) as cap:
        assert submit(cap, 2, 1, events=[]).revision == 2
    assert validate(path) == 2


def temporal(context, op, revision, begin, end, *, listing="series", mic="XNAS", provider_listing="PL-series"):
    request = body(context, op, revision, events=[])
    request["listing"] = [2, "S1", listing, str(op), mic, "USD", "etf", begin, end]
    request["mapping"] = ["synthetic", str(op), provider_listing, "Fix", "FIX", begin, end, "verified", True]
    request["observation"][1:3] = begin, end
    return request


def test_temporal_boundaries_and_stable_identity(managed):
    with open_synthetic_intake(managed.parent, authorize=True) as cap:
        cap.submit(encode(temporal(cap.context, 1, 0, "2025-01-01", "2025-06-01")))
        for start, end in (("2025-01-01", "2025-02-01"), ("2025-06-01", "2025-06-30"),
                           ("2025-03-01", "2025-03-10")):
            expect("malformed_evidence", cap.submit, encode(temporal(cap.context, 2, 1, start, end)))
        expect("malformed_evidence", cap.submit, encode(
            temporal(cap.context, 2, 1, "2025-06-02", "2025-06-03", mic="XNYS")))
        assert cap.submit(encode(temporal(cap.context, 2, 1, "2025-06-02", "2025-06-03"))).revision == 2
    assert validate(managed) == 2


def test_temporal_alias_and_provider_listing_domains(managed):
    with open_synthetic_intake(managed.parent, authorize=True) as cap:
        first = temporal(cap.context, 1, 0, "2025-01-01", "2025-06-01")
        cap.submit(encode(first))
        candidate = temporal(cap.context, 2, 1, "2025-05-01", "2025-05-31", listing="other")
        candidate["listing"][:2] = [3, "S3"]
        # Provider listing collision despite distinct instrument and distinct alias.
        candidate["mapping"][3:5] = ["Another", "ANOTHER"]
        expect("malformed_evidence", cap.submit, encode(candidate))
        # Same venue and case-insensitive alias despite distinct provider listing.
        candidate["mapping"][2:5] = ["OtherListing", "fix", "FIX"]
        expect("malformed_evidence", cap.submit, encode(candidate))
        candidate["listing"][4] = "XNYS"
        assert cap.submit(encode(candidate)).revision == 2
    assert validate(managed) == 2


def test_temporal_limit_and_query_plans(managed, capsys, monkeypatch):
    start = date(2000, 1, 1)
    timings = []
    with open_synthetic_intake(managed.parent, authorize=True) as cap:
        def unexpected_validation(_):
            pytest.fail("incremental intake reran full image validation")

        monkeypatch.setattr(intake, "validate_private_v5_image", unexpected_validation)
        for index in range(513):
            day = (start + timedelta(days=index * 2)).isoformat()
            raw = encode(temporal(cap.context, index + 1, index, day, day))
            before = perf_counter()
            cap.submit(raw)
            timings.append((perf_counter() - before) * 1000)
        def probe(index):
            end = (start + timedelta(days=index * 2)).isoformat()
            return encode(temporal(cap.context, 514, 513, start.isoformat(), end))
        expect("malformed_evidence", cap.submit, probe(511))
        expect("resource_limit", cap.submit, probe(512))
    assert validate(managed) == 513
    with closing(get_connection(managed, read_only=True)) as db:
        assert len(intake._mapping_candidates(db, "synthetic", 2, "PL-series", "XNAS", "FIX",
                                             "2000-01-01", (start + timedelta(days=1022)).isoformat())) == 512
        queries = {
            "receipt": ("SELECT observation_id,revision,fingerprint FROM evidence_intake_receipts "
                        "WHERE write_epoch=? AND operation_id=?", (b"A" * 16, b"B" * 16)),
            "revision": ("SELECT coalesce(max(revision),0) FROM evidence_intake_receipts", ()),
            "instrument": ("SELECT mapping_id FROM evidence_mapping_versions "
                           "WHERE provider_key=? AND instrument_id=? AND valid_from BETWEEN ? AND ?",
                           ("synthetic", 2, "2000-01-01", "2002-01-01")),
            "provider_listing": ("SELECT mapping_id,valid_through FROM evidence_mapping_versions WHERE provider_key=? "
                                 "AND provider_listing_key=? AND valid_from<? ORDER BY valid_from DESC LIMIT 1",
                                 ("synthetic", "PL-series", "2002-01-01")),
            "alias": ("SELECT mapping_id FROM evidence_mapping_versions WHERE provider_key=? AND mic=? "
                      "AND symbol_key=? AND valid_from BETWEEN ? AND ?", ("synthetic", "XNAS", "FIX", "2000", "2002")),
            "event": ("SELECT * FROM evidence_event_versions WHERE mapping_id=? AND event_key=? AND event_version=?",
                      (1, "split", "1")),
            "membership": ("SELECT * FROM evidence_observation_events WHERE observation_id=?", (1,)),
            "immutable_listing": ("SELECT * FROM evidence_listing_versions WHERE instrument_id=? "
                                  "AND listing_key=? AND listing_version=?", (2, "series", "1")),
            "predecessor": ("SELECT valid_through FROM evidence_listing_versions WHERE listing_key=? "
                            "AND valid_from<? ORDER BY valid_from DESC LIMIT 1", ("series", "2002-01-01")),
        }
        with capsys.disabled():
            print("\nintake milliseconds by history window (median, n=25):",
                  [(index, median(timings[index:index+25])) for index in (0, 244, 488)], "request bytes", len(raw))
            for label, (sql, params) in queries.items():
                plan = " ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql, params))
                assert "SEARCH" in plan
                print(label, plan)
            revision_ops = {row[1] for row in db.execute("EXPLAIN " + queries["revision"][0])}
            assert "Last" in revision_ops
