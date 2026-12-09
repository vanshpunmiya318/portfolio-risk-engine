"""Permanent controls for the private, non-operational V6 storage foundation."""

from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

import pytest

from riskengine.db import assessment_storage as storage, evidence_reconciliation as engine
from riskengine.db import evidence_snapshot, lifecycle, maintenance, private_v5, private_v6
from riskengine.db.action_evidence import ActionKind, Completeness
from riskengine.db.connection import get_connection
from test_database_private_v4 import v3
from test_database_private_v5 import ENCODINGS, instrument
from test_evidence_reconciliation import (
    DAY, NEXT, _durable_facts, _durable_scope, _event_row, enter_evidence, managed, snapshot_scope,
)
from test_local_access import issue_cookie, request, serving
from test_portfolio_management import call
from test_public_v3 import select
from test_public_v4 import xle
from test_public_v5 import managed_v4


# Independently transcribed B0 vectors. Keep literals independent of private V6 serializers.
CANDIDATE = (b'["riskengine.reconciliation-candidate",1,["61616161616161616161616161616161","11",null],'
             b'["11","S11","L11","XNYS","USD","etf"],["synthetic","d3b3-fixture","1","synthetic",'
             b'"explicit_historical_listing_v1","split_before_trades","fixture_marker_v1","604800"],'
             b'"1","2025-07-08T00:00:00.000000Z",[],[],[],[],[],[],[]]')
PIN = "d3b4a-244e6af6162824d777ca165e61dab0a232aa9937"
CANDIDATE_SHA = "577de8d6d8e470e3f8539c3b77dc77600a738b2ed768ccdfbb2eb6dba07f8d69"
INPUT_SHA = "7312e167a520420e6de3276a9db8b94aec11b472c19f96c53073f3db540af325"
RESULT_SHA = "07f9d36bb580e2363c1f87574b0fb36a5d0a6f8e400e2d943c5289176fdfb7ad"
CLOCK = "2025-07-08T00:00:00.000000Z"


def compact(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii")


def minimal():
    return ["riskengine.v6.fixture-input", 1, PIN, "1", "storage-fixture-v1",
            "storage-fixture-policy-v1", "1", CANDIDATE_SHA, ["61" * 16, "62" * 16, "0", CLOCK],
            [["61" * 16, "11", None], ["11", "S11", "L11", "XNYS", "USD", "etf"],
             ["synthetic", "d3b3-fixture", "1", "synthetic", "explicit_historical_listing_v1",
              "split_before_trades", "fixture_marker_v1", "604800"], "1", CLOCK, [], [], [], [], [], []],
            [], ["2025-07-08", "2025-07-08", [], False], [], []]


def persist(db, doc=None, *, candidate=CANDIDATE, alter_result=None, input_bytes=None):
    if doc is None:
        doc = minimal()
    doc[7] = sha256(candidate).hexdigest()
    encoded = compact(doc) if input_bytes is None else input_bytes
    key = sha256(encoded).digest()
    result = ["riskengine.v6.fixture-result", 1, key.hex(), doc[2], doc[3], doc[4],
              doc[5], "fixture_unassessed", [], []]
    if alter_result is not None:
        alter_result(result)
    result = compact(result)
    database, epoch, revision, _ = doc[8]
    _, instrument_id, parent = doc[9][0]
    db.execute("INSERT INTO corporate_action_assessments VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (key, int(instrument_id), int(parent) if parent is not None else None,
                bytes.fromhex(database), bytes.fromhex(epoch), int(revision),
                sha256(candidate).digest(), candidate, encoded, sha256(result).digest(), result))
    return key


def fixture_connection(path, *, read_only=False):
    target = Path(path).resolve().as_uri() + "?mode=ro" if read_only else path
    db = sqlite3.connect(target, uri=read_only, factory=private_v6._OfflineFixtureConnection)
    db.execute("PRAGMA foreign_keys = ON")
    return db


fixture_context = private_v6._offline_fixture_context


def fixture_verify(db, key=None, budget=None):
    with fixture_context(db) as context:
        return private_v6._verify_offline_fixture(db, context, assessment_id=key, work_budget=budget)


def refusal(operation, code, reason=None):
    with pytest.raises(storage.AssessmentError) as failure:
        operation()
    assert failure.value.code == code
    if reason is not None:
        assert failure.value.reason == reason


@pytest.fixture
def stage(tmp_path):
    source = tmp_path / "v5.db"
    with closing(get_connection(source)) as db, db:
        db.executescript(private_v5.private_v5_schema_sql())
        db.execute("INSERT INTO database_metadata VALUES (1,?,?)", (b"a" * 16, b"b" * 16))
        instrument(db, 11)
    before = source.read_bytes()
    with private_v6.private_v6_image(source, scratch_root=tmp_path) as target:
        yield target
    assert source.read_bytes() == before


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_exact_reference_empty_default_and_literal_fixture(tmp_path, encoding):
    original = tmp_path / "v5.db"
    with closing(get_connection(original)) as db, db:
        db.execute(f"PRAGMA encoding='{encoding}'")
        db.executescript(private_v5.private_v5_schema_sql())
        db.execute("INSERT INTO database_metadata VALUES (1,?,?)", (b"a" * 16, b"b" * 16))
        instrument(db, 11)
    before = original.read_bytes()
    with private_v6.private_v6_image(original, scratch_root=tmp_path) as path:
        with closing(fixture_connection(path)) as db, db:
            db.execute("BEGIN")
            assert db.execute("PRAGMA encoding").fetchone() == (encoding,)
            assert private_v6.validate_private_v6_image(db, (0, 0, 0)).assurance == "private_image_verified_empty"
            key = persist(db)
            refusal(lambda: private_v6.validate_private_v6_image(db), "admission_refused")
            refusal(lambda: private_v6._verify_offline_fixture(db, None), "admission_refused")
            verified = fixture_verify(db)
            assert verified.assurance == "private_fixture_image_verified" and not verified.activation_authorized
            assert fixture_verify(db, key).assurance == "private_fixture_record_verified"
            inspection = private_v6.inspect_private_v6_record(db, key)
            assert inspection.assurance == "inspection_only"
            assert inspection.stored_hash_matches == inspection.recognized_headers == (True, True, True)
            assert [item.hex() for item in inspection.computed_hashes] == [CANDIDATE_SHA, INPUT_SHA, RESULT_SHA]
            with closing(sqlite3.connect(":memory:")) as reference:
                reference.executescript(private_v6.private_v6_schema_sql())
                assert lifecycle._schema_objects(reference) == lifecycle._schema_objects(db)
            assert db.in_transaction
    assert original.read_bytes() == before and not path.exists()


@pytest.mark.parametrize(("index", "replacement", "axis"), [
    (0, "riskengine.v6.assessment-input", "input_format"), (1, 2, "input_format"),
    (2, "d3b4a-unregistered", "reconciliation_semantics"), (3, "2", "candidate_format"),
    (4, "operational-v1", "assessment_algorithm"), (6, "2", "result_format"),
])
def test_rehashed_unregistered_input_axes(stage, index, replacement, axis):
    with closing(fixture_connection(stage)) as db, db:
        doc = minimal()
        doc[index] = replacement
        key = persist(db, doc)
        assert key.hex() != INPUT_SHA and doc[7] == CANDIDATE_SHA
        refusal(lambda: fixture_verify(db, key), "unsupported_version", axis)


@pytest.mark.parametrize(("mutate", "code", "reason"), [
    (lambda r: r.__setitem__(0, "riskengine.v6.assessment-result"), "unsupported_version", "result_format"),
    (lambda r: r.__setitem__(5, "operational-v1"), "unsupported_version", "assessment_algorithm"),
    (lambda r: r.__setitem__(6, "nonmatching-policy"), "inconsistent_record", "version_tuple"),
    (lambda r: r.__setitem__(7, "eligible"), "inconsistent_record", "fixed fixture result"),
    (lambda r: r[8].append("warning"), "inconsistent_record", "fixed fixture result"),
])
def test_rehashed_result_corruption(stage, mutate, code, reason):
    with closing(fixture_connection(stage)) as db, db:
        key = persist(db, alter_result=mutate)
        refusal(lambda: fixture_verify(db, key), code, reason)


def test_distinct_scoped_assurance_and_no_historical_fallback(stage, monkeypatch):
    with closing(fixture_connection(stage)) as db, db:
        good = persist(db)
        altered = minimal()
        altered[11][3] = True
        bad = persist(db, altered, alter_result=lambda r: r.__setitem__(7, "eligible"))
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert fixture_verify(db, good).assessment_id == good
        refusal(lambda: fixture_verify(db), "inconsistent_record", "fixed fixture result")
        refusal(lambda: fixture_verify(db, bad), "inconsistent_record", "fixed fixture result")
        monkeypatch.setattr(storage, "_PINNED", None)
        monkeypatch.setattr(engine, "reconcile", lambda *a: pytest.fail("current evaluator called"))
        refusal(lambda: fixture_verify(db, good), "unsupported_version", "historical_evaluator_unavailable")
        assert private_v6.inspect_private_v6_record(db, good).assurance == "inspection_only"


def test_budget_limits_leave_snapshot_usable(stage):
    with closing(fixture_connection(stage)) as db, db:
        key = persist(db)
        size = sum(map(len, private_v6.inspect_private_v6_record(db, key).blobs))
        for budget in ((0, size, 1), (1, size - 1, 1), (1, size, 0)):
            refusal(lambda: fixture_verify(db, key, budget), "resource_limit")
            assert db.in_transaction
        assert fixture_verify(db, key, (1, size, 1)).assessments == 1
        doc = minimal()
        doc[11][3] = True
        persist(db, doc)
        refusal(lambda: fixture_verify(db, budget=(1, None, None)), "resource_limit", "aggregate visits")
        assert fixture_verify(db, budget=(2, None, 2)).assessments == 2


@pytest.mark.parametrize(("raw", "code"), [
    (b"[" * 25 + b"]" * 25, "resource_limit"),
    (b'["' + b'x' * 32769 + b'"]', "resource_limit"),
    (b'["\\ud800"]', "malformed_payload"),
    (b'[' + b'1' * 21 + b']', "resource_limit"),
], ids=["depth", "string", "surrogate", "integer"])
def test_lexical_bounds(raw, code):
    refusal(lambda: storage._decode(raw), code)


def test_exact_lexical_boundaries():
    assert storage._decode(b"[" * 24 + b"]" * 24)
    assert storage._decode(b'["' + b"x" * 32768 + b'"]') == ["x" * 32768]
    assert storage._decode(b'["\\ud83d\\ude00","\\n","\\u0000"]') == ["😀", "\n", "\0"]


@pytest.mark.parametrize("fault", ["TEMP", "attached", "schema", "check"])
def test_structural_guard_preserves_caller_transaction(stage, fault):
    with closing(fixture_connection(stage)) as db, db:
        db.execute("BEGIN")
        if fault == "TEMP":
            db.execute("CREATE TEMP TABLE shadow(x)")
        elif fault == "attached":
            db.execute("ATTACH DATABASE ':memory:' AS additional")
        elif fault == "schema":
            db.execute("CREATE TABLE unexpected(x)")
        else:
            db.execute("PRAGMA ignore_check_constraints=ON")
        refusal(lambda: private_v6.validate_private_v6_image(db), "incompatible_image")
        assert db.in_transaction


def encode_capture(value, *, assessment=(), portfolios=()):
    parent, scope = value.parent, value.scope
    contract = [*scope.contract[:-1], str(scope.contract[-1])]
    clock = engine._clock(scope.clock)
    mapping_list = sorted(value.mappings, key=lambda item: (item.mapping.provider, item.mapping.version))
    observations = sorted(value.observations, key=lambda item: (item.mapping.provider, item.mapping.version,
                                                               item.observation))
    return ["riskengine.v6.fixture-input", 1, PIN, "1", "storage-fixture-v1", "storage-fixture-policy-v1", "1", "",
            [parent.database_id.hex(), value.snapshot.write_epoch.hex(), str(value.snapshot.revision), clock],
            [engine._parent(parent), engine._listing(scope.listing), contract, str(scope.policy_version), clock,
             [[item.anchor.isoformat(), item.cutoff.isoformat()] for item in scope.coverage],
             [day.isoformat() for day in scope.acquisition_days],
             list(map(engine._member, value.parent_members)), list(map(engine._mapping, mapping_list)),
             [[[row.mapping.provider, str(parent.instrument), row.mapping.version], *engine._observation(row)[1:]]
              for row in observations], list(map(engine._bridge, value.bridges))],
            list(map(engine._mapping, assessment)),
            [scope.clock.date().isoformat(), scope.clock.date().isoformat(), [], False], list(portfolios), []]


def linked_capture(db, value, *, candidate=None):
    if candidate is None:
        outcome = engine.reconcile(value)
        assert outcome.candidate is not None, outcome.diagnostics
        candidate = engine.canonical_candidate(outcome.candidate)
    key = persist(db, encode_capture(value), candidate=candidate)
    for mapping in value.mappings:
        identifier, = db.execute("SELECT mapping_id FROM evidence_mapping_versions WHERE mapping_version=?",
                                 (mapping.mapping.version,)).fetchone()
        db.execute("INSERT INTO corporate_action_assessment_mappings VALUES (?,?,1,0)", (key, identifier))
    for obs in value.observations:
        observation_id, mapping_id = db.execute(
            "SELECT observation_id,mapping_id FROM evidence_observations WHERE observation_key=?",
            (obs.observation,),
        ).fetchone()
        db.execute("INSERT INTO corporate_action_assessment_observations VALUES (?,?,?,1)",
                   (key, observation_id, mapping_id))
    return key


def test_durable_omission_boundary_and_missing_link(managed, tmp_path):
    _durable_facts(managed, [(DAY, Completeness.EVENT_FREE, [], {}),
                             (NEXT, Completeness.PARTIAL, [_event_row(kind="unsupported")], {})])
    with evidence_snapshot.open_reconciliation_snapshot(managed.parent, authorize=True) as load:
        full = load(_durable_scope())
    refused = engine.reconcile(full)
    assert any(item.reason is engine.Reason.UNSUPPORTED for item in refused.diagnostics)
    assert refused.candidate is None
    narrow = replace(full, observations=tuple(row for row in full.observations if row.covered.start == DAY))
    assert len(narrow.observations) == 1
    with private_v6.private_v6_image(managed, scratch_root=tmp_path) as staged:
        with closing(fixture_connection(staged)) as db, db:
            key = linked_capture(db, narrow)
            assert not fixture_verify(db, key).activation_authorized
            db.execute("DELETE FROM corporate_action_assessment_observations WHERE assessment_id=?", (key,))
            refusal(lambda: fixture_verify(db, key), "invalid_reference", "observation link set")
    assert xle(managed) == (5, 10, 500, 50)


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_xle_candidate_inert_and_private_admission(v3, tmp_path, encoding, monkeypatch):
    managed = managed_v4(v3, tmp_path, encoding)
    maintenance.migrate_database(managed.parent, to_version=5)
    enter_evidence(managed)
    before = managed.read_bytes()
    with evidence_snapshot.open_reconciliation_snapshot(managed.parent, authorize=True) as load:
        captured = load(snapshot_scope())
    member, = captured.parent_members
    event, = captured.observations[0].scoped_events()
    bridge = engine.LegacyBridge(captured.parent, member.original_id, DAY, ActionKind.SPLIT,
                                 member.ratio_bits, captured.mappings[0], engine._event(event),
                                 (), engine.Intent.REPLACE)
    capture = replace(captured, bridges=(bridge,))
    assert engine.reconcile(capture).candidate.materialized_slots[0][1].hex() == "4008000000000000"
    with private_v6.private_v6_image(managed, scratch_root=tmp_path) as staged:
        with closing(fixture_connection(staged)) as db, db:
            linked_capture(db, capture)
            assert fixture_verify(db).assessments == 1
        staged_bytes = staged.read_bytes()
        with closing(fixture_connection(staged, read_only=True)) as db:
            db.execute("BEGIN")
            assert fixture_verify(db).assessments == 1
        assert staged.read_bytes() == staged_bytes and xle(staged) == (5, 10, 500, 50)
        if encoding == "UTF-8":
            for path in (managed, staged):
                select(path, monkeypatch)
                with serving(monkeypatch) as port:
                    cookie = issue_cookie(port)
                    assert request(port, "/ready")[0] == call(port, cookie)[0] == 503
    assert managed.read_bytes() == before


@pytest.mark.parametrize("point", ["_install_schema", "validate_private_v6_image"])
def test_failed_staging_never_yields_or_leaks(tmp_path, monkeypatch, point):
    # Stage failure against a fresh standalone V5 image, not the V6 verification fixture.
    with private_v5.private_v5_image(scratch_root=tmp_path) as original:
        baseline = original.read_bytes()
        roots = set(tmp_path.iterdir())
        real = getattr(private_v6, point)

        def fail(*args, **kwargs):
            real(*args, **kwargs)
            raise RuntimeError("injected stage failure")

        monkeypatch.setattr(private_v6, point, fail)
        with pytest.raises(RuntimeError, match="injected"):
            with private_v6.private_v6_image(original, scratch_root=tmp_path):
                pytest.fail("partial stage yielded")
        assert original.read_bytes() == baseline and set(tmp_path.iterdir()) == roots


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_independent_role_budgets_and_shared_row_overflow(tmp_path, encoding):
    from datetime import date, timedelta
    from riskengine.db.action_evidence import IdentityState, Interval, Listing, Mapping
    from test_database_private_v5 import CONTRACT, observation, scope as evidence_mapping

    donor = tmp_path / "role-source.db"
    with closing(get_connection(donor)) as db, db:
        db.execute(f"PRAGMA encoding='{encoding}'")
        db.executescript(private_v5.private_v5_schema_sql())
        db.execute("INSERT INTO database_metadata VALUES (1,?,?)", (b"a" * 16, b"b" * 16))
        instrument(db, 11)
        db.execute("INSERT INTO evidence_contract_versions VALUES (1,?,?,?,?,?,?,?,?)", CONTRACT)
        facts = []
        listing = Listing(11, "S11", "L11", "XNAS", "USD", "etf")
        for index in range(1, 257):
            day = date(2024, 1, 1) + timedelta(days=index)
            fields = evidence_mapping(db, index, 11, day.isoformat(), day.isoformat(), "L11")
            observation(db, fields, sequence=index, mapping_id=index, epoch=b"b" * 16,
                        operation=index.to_bytes(16, "big"))
            span = Interval(day, day)
            item = Mapping(listing, "synthetic", "PL", "Fix", str(index), span, IdentityState.VERIFIED, True)
            facts.append(engine.HistoricalMapping(item, str(index), span))
    before = donor.read_bytes()
    with private_v6.private_v6_image(donor, scratch_root=tmp_path) as target:
        with closing(fixture_connection(target)) as db, db:
            ordered_a = sorted(facts[128:], key=lambda item: item.mapping.version)
            doc = minimal()
            doc[8][2] = "256"
            doc[9][8] = [engine._mapping(item) for item in sorted(facts[:128], key=lambda item: item.mapping.version)]
            doc[10] = [engine._mapping(item) for item in ordered_a]
            trades = []
            assertions = []
            for index, item in enumerate(facts[128:], 1):
                when = item.mapping.valid.start.isoformat()
                trades.append([str(index), "11", when, "BUY", "3ff0000000000000",
                               "3ff0000000000000", "USD", "fixture"])
                assertions.append([str(index), ["synthetic", "11", item.mapping.version],
                                   item.listing_version, "split_before_trades"])
            doc[12] = [["1", "USD", trades, [], assertions]]
            key = persist(db, doc)
            db.executemany("INSERT INTO corporate_action_assessment_mappings VALUES (?,?,?,?)",
                           ((key, index, int(index <= 128), int(index > 128)) for index in range(1, 257)))
            assert fixture_verify(db, key).assessments == 1
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("INSERT INTO corporate_action_assessment_observations VALUES (?,129,129,1)", (key,))
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("INSERT INTO corporate_action_assessment_mappings VALUES (?,1,1,1)", (key,))
            db.execute("UPDATE corporate_action_assessment_mappings SET assessment_role=1 WHERE mapping_id=1")
            assert db.execute("SELECT count(*),sum(assessment_role) FROM corporate_action_assessment_mappings"
                              ).fetchone() == (256, 129)
            refusal(lambda: fixture_verify(db, key), "resource_limit", "dependency links")
            db.execute("UPDATE corporate_action_assessment_mappings SET assessment_role=0 WHERE mapping_id=1")
            assert fixture_verify(db, key).assessments == 1
            shared = json.loads(compact(doc))
            shared_a = sorted((facts[0], *facts[129:]), key=lambda item: item.mapping.version)
            shared[10] = list(map(engine._mapping, shared_a))
            shared[12][0][2][0][2] = facts[0].mapping.valid.start.isoformat()
            shared[12][0][4][0] = ["1", ["synthetic", "11", "1"], "1", "split_before_trades"]
            shared_key = persist(db, shared)
            db.executemany("INSERT INTO corporate_action_assessment_mappings VALUES (?,?,?,?)", (
                (shared_key, index, int(index <= 128), int(index == 1 or index > 129))
                for index in range(1, 257) if index != 129
            ))
            assert fixture_verify(db, shared_key).assessments == 1
    assert donor.read_bytes() == before


def test_late_receipt_rehashed_parent_and_candidate_corruption(managed, tmp_path):
    _durable_facts(managed, [(DAY, Completeness.EVENT_FREE, [], {}),
                             (NEXT, Completeness.EVENT_FREE, [], {})])
    with evidence_snapshot.open_reconciliation_snapshot(managed.parent, authorize=True) as load:
        base = load(_durable_scope(cutoff=NEXT))
    original_result = engine.reconcile(base)
    assert original_result.candidate
    original = engine.canonical_candidate(original_result.candidate)
    with private_v6.private_v6_image(managed, scratch_root=tmp_path) as staged:
        with closing(fixture_connection(staged)) as db, db:
            key = linked_capture(db, base)
            assert fixture_verify(db, key).assessments == 1
            too_early = replace(base, snapshot=replace(base.snapshot, revision=1))
            late = linked_capture(db, too_early, candidate=original)
            refusal(lambda: fixture_verify(db, late), "invalid_reference", "observation after capture")
            invalid_parent = replace(base, parent_members=(replace(base.parent_members[0], ratio_bits=b'a' * 8),))
            bad = linked_capture(db, invalid_parent, candidate=original)
            refusal(lambda: fixture_verify(db, bad), "invalid_reference", "historical legacy members")
            other = json.loads(original)
            other[6] = "2025-12-05T00:00:00.000000Z"
            changed = linked_capture(db, base, candidate=compact(other))
            refusal(lambda: fixture_verify(db, changed), "inconsistent_record", "pinned candidate replay")
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_published_cancellation_bridge_replays(managed, tmp_path):
    event = _event_row()
    cancel = _event_row("2", kind="cancellation", predecessor="1")
    _durable_facts(managed, [(DAY, Completeness.EVENT_FREE, [], {}),
                             (NEXT, Completeness.EVENT_FREE, [event, cancel], {})])
    with evidence_snapshot.open_reconciliation_snapshot(managed.parent, authorize=True) as load:
        base = load(_durable_scope())
    member, = base.parent_members
    bridge = engine.LegacyBridge(base.parent, member.original_id, DAY, ActionKind.SPLIT, member.ratio_bits,
                                 base.mappings[0], engine.EventReference("1", "lineage", "2"),
                                 (engine.EventReference("1", "lineage", "1"),), engine.Intent.CANCEL)
    capture = replace(base, bridges=(bridge,))
    replay = engine.reconcile(capture)
    assert replay.candidate and replay.candidate.members == ()
    with private_v6.private_v6_image(managed, scratch_root=tmp_path) as staged:
        with closing(fixture_connection(staged)) as db, db:
            assert fixture_verify(db, linked_capture(db, capture)).assessments == 1


@pytest.mark.parametrize("statement", [
    "DROP INDEX corporate_action_assessments_parent_idx",
    "CREATE INDEX unapproved ON corporate_action_assessments(evidence_revision)",
    "ALTER TABLE corporate_action_assessments ADD COLUMN profile TEXT",
])
def test_schema_reference_rejects_missing_changed_and_unexpected_objects(stage, statement):
    with closing(fixture_connection(stage)) as db, db:
        db.execute("BEGIN")
        db.execute(statement)
        refusal(lambda: private_v6.validate_private_v6_image(db), "incompatible_image", "exact V6 schema")


def test_persisted_user_metadata_cannot_enable_fixture_admission(stage):
    with closing(fixture_connection(stage)) as db, db:
        key = persist(db)
        db.execute("PRAGMA application_id=1234")
        refusal(lambda: private_v6.validate_private_v6_image(db), "admission_refused")
        assert fixture_verify(db, key).assessments == 1
    with closing(get_connection(stage)) as ordinary:
        calls = []

        def caller_authorizer(*args):
            calls.append(args)
            return sqlite3.SQLITE_OK

        ordinary.set_authorizer(caller_authorizer)
        ordinary.execute("BEGIN")
        refusal(lambda: fixture_verify(ordinary, key), "admission_refused",
                "active external fixture connection required")
        calls.clear()
        ordinary.execute("SELECT user_version FROM pragma_user_version").fetchone()
        assert calls and ordinary.in_transaction


def test_noncanonical_rehashed_payload(stage):
    raw = compact(minimal()) + b" "
    with closing(fixture_connection(stage)) as db, db:
        key = persist(db, input_bytes=raw)
        refusal(lambda: fixture_verify(db, key), "noncanonical_payload")


def test_foreign_key_guard_checks_existing_violation_even_if_writes_disable_fks(stage):
    with closing(fixture_connection(stage)) as db, db:
        db.execute("PRAGMA foreign_keys=OFF")
        key = persist(db)
        db.execute("INSERT INTO corporate_action_assessment_mappings VALUES (?,1,1,0)", (key,))
        refusal(lambda: fixture_verify(db, key), "incompatible_image")


@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("termination", ["commit", "rollback"])
def test_fixture_context_expires_across_transactions(tmp_path, encoding, termination):
    # Initialize the encoding before creating schema objects.
    path = tmp_path / "fixture.db"
    with closing(fixture_connection(path)) as db:
        db.execute(f"PRAGMA encoding='{encoding}'")
        db.executescript(private_v6.private_v6_schema_sql())
        db.execute("INSERT INTO database_metadata VALUES (1,?,?)", (b"a" * 16, b"b" * 16))
        instrument(db, 11)
        key = persist(db)
        db.commit()
        db.execute("BEGIN")
        with fixture_context(db) as context:
            def verify(digest=None):
                return private_v6._verify_offline_fixture(db, context, assessment_id=digest)

            assert verify().assurance == "private_fixture_image_verified"
            assert verify(key).assurance == "private_fixture_record_verified"
            assert db.in_transaction
            getattr(db, termination)()
            assert not db.in_transaction
            refusal(verify, "admission_refused", "external fixture snapshot expired")
            db.execute("BEGIN")
            assert db.in_transaction
            refusal(lambda: verify(key), "admission_refused", "external fixture snapshot expired")
            assert fixture_verify(db, key).assessment_id == key
            assert db.in_transaction


@pytest.mark.parametrize("end", ["normal", "exception", "script", "implicit", "savepoint", "close"])
def test_fixture_context_scope_exit_and_other_transaction_endings(stage, end, monkeypatch):
    class Injected(Exception):
        pass

    with closing(fixture_connection(stage)) as db, closing(fixture_connection(stage)) as other:
        key = persist(db)
        db.commit()
        db.execute("SAVEPOINT outer" if end == "savepoint" else "BEGIN")
        try:
            with fixture_context(db) as context:
                def verify(budget=None):
                    return private_v6._verify_offline_fixture(db, context, work_budget=budget)

                refusal(lambda: private_v6._verify_offline_fixture(other, context), "admission_refused",
                        "external fixture context required")
                refusal(lambda: verify((0, None, None)), "resource_limit", "aggregate visits")
                assert db.in_transaction and verify().assessments == 1
                with monkeypatch.context() as patch:
                    def fail(*args):
                        raise Injected
                    patch.setattr(private_v6, "verify_record", fail)
                    with pytest.raises(Injected):
                        verify()
                assert db.in_transaction
                if end == "exception":
                    raise Injected
                if end == "script":
                    db.executescript("BEGIN;")
                elif end == "implicit":
                    with pytest.raises(sqlite3.IntegrityError):
                        db.execute("INSERT OR ROLLBACK INTO instruments SELECT * FROM instruments")
                    assert not db.in_transaction
                    db.execute("UPDATE instruments SET name=name")
                elif end == "savepoint":
                    db.execute("SAVEPOINT inner")
                    db.execute("RELEASE inner")
                    assert verify().assessments == 1
                    db.execute("RELEASE outer")
                    assert not db.in_transaction
                    db.execute("SAVEPOINT outer")
                elif end == "close":
                    db.close()
                if end not in ("normal", "exception"):
                    refusal(verify, "admission_refused", "external fixture snapshot expired")
        except Injected:
            assert end == "exception"
        refusal(verify, "admission_refused", "external fixture snapshot expired")
        if end != "close":
            assert db.in_transaction
            assert fixture_verify(db, key).assessments == 1


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_durable_membership_budget(tmp_path, encoding, monkeypatch):
    from test_database_private_v5 import CONTRACT, observation, scope

    donor = tmp_path / "membership-source.db"
    events = tuple((f"E{i:03}", "1", "2025-07-02", "unsupported", None, None, None)
                   for i in range(128))
    with closing(get_connection(donor)) as db, db:
        db.execute(f"PRAGMA encoding='{encoding}'")
        db.executescript(private_v5.private_v5_schema_sql())
        db.execute("INSERT INTO database_metadata VALUES (1,?,?)", (b"a" * 16, b"b" * 16))
        instrument(db, 11)
        db.execute("INSERT INTO evidence_contract_versions VALUES (1,?,?,?,?,?,?,?,?)", CONTRACT)
        mappings = {
            1: scope(db, 1, 11, "2025-07-01", "2025-07-03", "L11"),
            2: scope(db, 2, 11, "2025-07-04", "2025-07-06", "L11"),
        }
        for index in range(1, 67):
            mapping = 2 if 33 <= index <= 64 else 1
            bodies = events if mapping == 1 else tuple(
                (name, version, "2025-07-05", kind, prior, before, after)
                for name, version, _, kind, prior, before, after in events
            )
            observation(db, mappings[mapping], sequence=index, mapping_id=mapping, epoch=b"b" * 16,
                        operation=index.to_bytes(16, "big"), events=bodies[:1] if index == 66 else bodies)
        assert private_v5.validate_private_v5_image(db) == 66
    before = donor.read_bytes()
    with private_v6.private_v6_image(donor, scratch_root=tmp_path) as stage:
        with closing(fixture_connection(stage)) as db, db:
            mappings = {index: storage._historical_mapping(db, index, 66) for index in (1, 2)}
            observed = {
                index: storage._bound_observation(db, index, mappings[mapping].mapping, 66)
                for index, mapping in db.execute("SELECT observation_id,mapping_id FROM evidence_observations")
            }
            listing = mappings[1].mapping.listing
            base = engine.ReconciliationInput(
                engine.Scope(listing, (), (), storage._clock(CLOCK)),
                engine.ParentIdentity(b"a" * 16, 11, None), (), tuple(mappings.values()),
                tuple(observed[index] for index in range(1, 65)), engine.SnapshotContext(66, b"b" * 16),
            )
            exact = linked_capture(db, base)
            good = linked_capture(db, replace(base, observations=()))
            assert db.execute("SELECT count(*) FROM evidence_event_versions").fetchone() == (256,)

            def inconsistent(indices, declared):
                value = replace(base, observations=tuple(observed[i] for i in indices))
                doc = json.loads(compact(encode_capture(value)))
                for row in doc[9][9]:
                    row[11] = row[11][:declared]
                key = persist(db, doc)
                db.executemany("INSERT INTO corporate_action_assessment_mappings VALUES (?,?,1,0)",
                               ((key, index) for index in mappings))
                db.executemany(
                    "INSERT INTO corporate_action_assessment_observations VALUES (?,?,?,1)",
                    ((key, i, int(observed[i].mapping.version)) for i in indices),
                )
                return key

            zero = inconsistent(range(1, 66), 0)
            nonzero = inconsistent(range(1, 66), 1)
            plus_one = inconsistent((*range(1, 65), 66), 1)
            mismatch = inconsistent((1,), 1)
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []

            counts = []
            original = storage._bound_observation

            def measure(*args):
                item = original(*args)
                counts.append(len(item.events))
                return item

            monkeypatch.setattr(storage, "_bound_observation", measure)
            assert fixture_verify(db, exact, (1, None, 1)).assessment_id == exact
            assert counts == [128] * 64
            counts.clear()
            for key in (zero, nonzero, plus_one):
                refusal(lambda: fixture_verify(db, key, (1, None, 0)), "resource_limit",
                        "durable observation memberships")
                assert counts == [] and db.in_transaction
            refusal(lambda: fixture_verify(db, mismatch), "invalid_reference", "observation facts or membership")
            assert counts == [128]
            # Remove the in-budget mismatch so whole-image failure is uniquely an overflow.
            db.execute("DELETE FROM corporate_action_assessment_observations WHERE assessment_id=?", (mismatch,))
            db.execute("DELETE FROM corporate_action_assessment_mappings WHERE assessment_id=?", (mismatch,))
            db.execute("DELETE FROM corporate_action_assessments WHERE assessment_id=?", (mismatch,))
            refusal(lambda: fixture_verify(db), "resource_limit", "durable observation memberships")
            counts.clear()
            assert fixture_verify(db, good).assessment_id == good
            assert counts == [] and db.in_transaction
    assert donor.read_bytes() == before
