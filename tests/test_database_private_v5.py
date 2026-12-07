from contextlib import closing
from hashlib import sha256
import sqlite3

import pytest

from riskengine.db import lifecycle, private_v5
from riskengine.db.application_writes import ApplicationWriteError, ApplicationWrites
from riskengine.db.connection import get_connection
from riskengine.db.evidence_encoding import decimal_component, stored_component
from riskengine.db.legacy_writes import require_legacy_write
from riskengine.db.private_v4 import private_v4_image, validate_private_v4_image
from riskengine.db.schema.loader import schema_sql
from test_database_private_v4 import populate, v3
from test_local_access import issue_cookie, request, serving
from test_portfolio_management import call
from test_public_v3 import select
from test_public_v4 import xle


ERR = lifecycle.DatabaseLifecycleError
EPOCH1 = b"a" * 16
EPOCH2 = b"b" * 16
OP = b"o" * 16
CONTRACT = ("synthetic", "d3b3-fixture", "1", "synthetic", "explicit_historical_listing_v1",
            "split_before_trades", "fixture_marker_v1", 604800)
STAMP = "2025-12-05T13:00:00.000000Z"
ENCODINGS = ("UTF-8", "UTF-16le", "UTF-16be")


# Independent fixture serialization. The production encoder and receipt
# reconstruction are never called when writing expected fixture receipts.
def fixture_request(revision, epoch, operation, listing, mapping, observation, events):
    import json

    return json.dumps([
        "riskengine.evidence-intake", 1, epoch.hex(), operation.hex(), str(revision - 1),
        [*CONTRACT[:-1], "604800"], [str(listing[0]), *listing[1:]], list(mapping),
        list(observation), sorted(events, key=lambda e: (e[0], e[1])),
    ], separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def instrument(db, identity=1):
    db.execute("INSERT INTO instruments VALUES (?, ?, 'Fixture', 'etf', 'USD', NULL, NULL, 'inherited_unknown')",
               (identity, f"FIX{identity}"))


def scope(db, key=1, identity=1, start="2025-01-01", end="2025-12-31", listing_key="L", provider_key="PL",
          symbol="Fix"):
    listing = (identity, f"S{identity}", listing_key, str(key), "XNAS", "USD", "etf", start, end)
    mapping = ("synthetic", str(key), provider_key, symbol, symbol.upper(), start, end, "verified", True)
    db.execute("INSERT INTO evidence_listing_versions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (key, *listing))
    db.execute("INSERT INTO evidence_mapping_versions VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (key, key, identity, "XNAS", *mapping))
    return listing, mapping


def observation(db, scope_facts, *, sequence=1, mapping_id=1, epoch=EPOCH1, operation=OP,
                events=(), flags=(False, False, False), complete="partial", closure=None, final=None):
    listing, mapping = scope_facts
    obs = (f"OBS{sequence}", mapping[5], mapping[6], STAMP, complete, "synthetic", final, closure, *flags)
    db.execute("INSERT INTO evidence_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (sequence, mapping_id, *obs))
    for event, version, day, kind, prior, before, after in events:
        # Reuse immutable facts previously seen in another observation.
        values = (mapping_id, event, version, day, kind, prior, *(before or (None, None)), *(after or (None, None)))
        db.execute("INSERT INTO evidence_event_versions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                   "ON CONFLICT (mapping_id, event_key, event_version) DO NOTHING", values)
        db.execute("INSERT INTO evidence_observation_events VALUES (?, ?, ?, ?)",
                   (sequence, mapping_id, event, version))
    data = fixture_request(sequence, epoch, operation, listing, mapping, obs, events)
    db.execute("INSERT INTO evidence_intake_receipts VALUES (?, ?, ?, 1, ?, ?)",
               (sequence, epoch, operation, sha256(data).digest(), sequence))
    return data


def split(version="1", prior=None, before=("1", "0"), after=("2", "0"), event="split"):
    return event, version, "2025-12-05", "split", prior, before, after


@pytest.fixture
def image(tmp_path):
    with private_v5.private_v5_image(scratch_root=tmp_path) as path:
        yield path


@pytest.fixture
def populated(image):
    with closing(get_connection(image)) as db, db:
        populate_evidence(db)
    return image


def populate_evidence(db):
    instrument(db)
    db.execute("INSERT INTO evidence_contract_versions VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)", CONTRACT)
    observation(db, scope(db), events=(split(),))


@pytest.fixture(params=ENCODINGS)
def encoded_populated(tmp_path, request):
    image = tmp_path / "encoded-evidence.db"
    with closing(get_connection(image)) as db, db:
        db.execute(f"PRAGMA encoding='{request.param}'")
        db.executescript(private_v5.private_v5_schema_sql())
        assert db.execute("PRAGMA encoding").fetchone() == (request.param,)
        db.execute("INSERT INTO database_metadata VALUES (1, ?, ?)", (b'd' * 16, b'e' * 16))
        populate_evidence(db)
        assert private_v5.validate_private_v5_image(db) == 1
    return image


def validate(path):
    with closing(get_connection(path, read_only=True)) as db:
        return private_v5.validate_private_v5_image(db)


def test_empty_and_strict_v5(image):
    assert validate(image) == 0
    with closing(get_connection(image)) as db:
        assert len([r for r in db.execute("PRAGMA table_list") if r[1].startswith("evidence_") and r[-1]]) == 7
        with pytest.raises(ERR, match="version 4"):
            validate_private_v4_image(db)
        db.execute("PRAGMA ignore_check_constraints=ON")
        with pytest.raises(ERR, match="CHECK constraints"):
            private_v5.validate_private_v5_image(db)


def test_multiple_scopes_observations_and_epochs(image):
    with closing(get_connection(image)) as db, db:
        instrument(db)
        instrument(db, 2)
        db.execute("INSERT INTO evidence_contract_versions VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)", CONTRACT)
        first = scope(db, end="2025-12-15")
        second = scope(db, 2, 2, start="2025-12-16", listing_key="L2")
        observation(db, first, complete="complete_event_free", closure="fixture-closed-v1", final="2025-12-15")
        observation(db, second, sequence=2, mapping_id=2, epoch=EPOCH2)
        base = split()
        correction = split("2", "1", ("2", "0"), ("4", "0"))
        tombstone = ("split", "3", "2025-12-05", "cancellation", "2", None, None)
        observation(db, first, sequence=3, epoch=EPOCH2, operation=b"p"*16,
                    events=(base, correction, tombstone), final="2025-12-04")
        competing = split("4", "1", after=("200000000000000000001", "-20"))
        observation(db, first, sequence=4, epoch=EPOCH2, operation=b"q"*16,
                    events=(base, competing), flags=(True, False, True))
        observation(db, first, sequence=5, epoch=EPOCH2, operation=b"r"*16, events=(
            ("other", "1", "2025-12-10", "unsupported", None, None, None),
        ))
    assert validate(image) == 5


@pytest.mark.parametrize(("sql", "reason"), [
    ("UPDATE evidence_contract_versions SET contract_key='unknown'", "unrecognized_evidence_contract"),
    ("UPDATE evidence_contract_versions SET maximum_age_seconds=1", "unrecognized_evidence_contract"),
    ("UPDATE evidence_mapping_versions SET provider_key='other'", "mapping_contract_provider_mismatch"),
    ("UPDATE evidence_listing_versions SET valid_from='2025-02-30'", "invalid_evidence_calendar_date"),
    ("UPDATE evidence_listing_versions SET valid_from='2025-01-02'", "mapping_outside_historical_listing"),
    ("UPDATE evidence_observations SET covered_from='2024-01-01'", "invalid_evidence"),
    ("UPDATE evidence_observations SET closure_reference='unrecognized'", "unrecognized_fixture_closure"),
    ("UPDATE evidence_observations SET retrieved_at_utc='2025-02-30T13:00:00.000000Z'", "invalid_evidence_timestamp"),
    ("UPDATE evidence_observations SET observation_key=' obs'", "noncanonical_evidence_identifier"),
    ("UPDATE evidence_event_versions SET before_exponent=478", "invalid_ratio"),
    ("UPDATE evidence_event_versions SET after_exponent=-478", "invalid_ratio"),
    ("UPDATE evidence_event_versions SET after_exponent=-310", "unrepresentable_ratio"),
    ("UPDATE evidence_event_versions SET after_coefficient='100000000000000000001', after_exponent=-20",
     "unrepresentable_ratio"),
    ("UPDATE evidence_intake_receipts SET fingerprint=zeroblob(32)", "evidence_fingerprint_mismatch"),
    ("UPDATE evidence_intake_receipts SET fingerprint_version=2", "unsupported_evidence_fingerprint_version"),
    ("UPDATE evidence_intake_receipts SET revision=2", "noncontiguous_evidence_revision"),
    ("DELETE FROM evidence_intake_receipts", "orphan_evidence_fact_or_missing_receipt"),
    ("DELETE FROM evidence_observation_events", "orphan_evidence_fact_or_missing_receipt"),
])
def test_semantic_corruption_with_clean_sqlite(populated, sql, reason):
    with closing(get_connection(populated)) as db, db:
        db.execute(sql)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(ERR, match=reason):
            private_v5.validate_private_v5_image(db)


@pytest.mark.parametrize(("intervals", "allowed"), [
    ((("2025-01-01", "2025-12-31"), ("2025-03-01", "2025-03-02"), ("2025-09-01", "2025-11-01")), False),
    ((("2025-01-01", "2025-10-31"), ("2025-01-01", "2025-01-02")), False),
    ((("2025-01-01", "2025-01-02"), ("2025-01-03", "2025-02-02"), ("2025-12-30", "2025-12-31")), True),
    ((("2025-01-01", "2025-02-01"), ("2025-02-01", "2025-02-02")), False),
])
@pytest.mark.parametrize("collision", ["provider_key", "mic_alias", "instrument"])
def test_temporal_interval_sweep(image, intervals, allowed, collision):
    with closing(get_connection(image)) as db, db:
        db.execute("INSERT INTO evidence_contract_versions VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)", CONTRACT)
        instrument(db)
        for number, (first, last) in enumerate(intervals, 1):
            if number > 1 and collision != "instrument":
                instrument(db, number)
            facts = scope(db, number, 1 if collision == "instrument" else number, first, last,
                          listing_key=f"L{number}", provider_key="PL" if collision == "provider_key" else f"PL{number}",
                          symbol="Fix" if collision == "mic_alias" else f"Fix{number}")
            observation(db, facts, sequence=number, mapping_id=number, operation=bytes([number])*16)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        if allowed:
            assert private_v5.validate_private_v5_image(db) == len(intervals)
        else:
            with pytest.raises(ERR, match="overlapping_historical_identity"):
                private_v5.validate_private_v5_image(db)


def test_temporal_index_plan(image):
    with closing(get_connection(image)) as db:
        plan = db.execute("""
            EXPLAIN QUERY PLAN SELECT valid_through FROM evidence_mapping_versions
            WHERE provider_key=? AND provider_listing_key=? AND valid_from < ?
            ORDER BY valid_from DESC LIMIT 1
        """, ("synthetic", "PL", "2025-03-01")).fetchall()
        assert "SEARCH" in plan[0][-1] and "evidence_mapping_listing_start_idx" in plan[0][-1]


def test_disjoint_listing_versions_cannot_move_a_stable_key(image):
    with closing(get_connection(image)) as db, db:
        instrument(db)
        instrument(db, 2)
        db.execute("INSERT INTO evidence_contract_versions VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)", CONTRACT)
        observation(db, scope(db, end="2025-12-15"))
        second = scope(db, 2, 2, start="2025-12-16")
        observation(db, second, sequence=2, mapping_id=2, operation=b"p"*16)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(ERR, match="unstable_historical_listing_key"):
            private_v5.validate_private_v5_image(db)


def test_schema_fences_cross_scope_and_duplicate_receipts(populated):
    with closing(get_connection(populated)) as db, db:
        instrument(db, 2)
        second = scope(db, 2, 2, listing_key="L2", provider_key="PL2", symbol="Fix2")
        observation(db, second, sequence=2, mapping_id=2, operation=b"p"*16, events=(split(),))
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            db.execute("UPDATE evidence_observation_events SET mapping_id=2 WHERE observation_id=1")
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute("INSERT INTO evidence_intake_receipts VALUES (3, ?, ?, 1, zeroblob(32), 1)",
                       (EPOCH2, OP))
        assert private_v5.validate_private_v5_image(db) == 2


@pytest.mark.parametrize(("field", "value"), [
    ("currency", "USD\x00invalid"), ("mic", "XNAS\x00invalid"),
    ("currency", "\x00SD"), ("mic", "\x00NAS"),
    ("currency", "US\x00"), ("mic", "XNA\x00"),
    ("currency", "USD\x00"), ("mic", "XNAS\x00"),
    ("currency", "US"), ("mic", "XNA"), ("currency", "USDX"), ("mic", "XNASX"),
    ("currency", "\uFF35SD"), ("mic", "\uFF38NAS"), ("currency", "usd"), ("mic", "xnas"),
])
def test_listing_code_sql_rejects_noncanonical_values(encoded_populated, field, value):
    with closing(get_connection(encoded_populated)) as db, db:
        db.execute("PRAGMA defer_foreign_keys=ON")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            db.execute(f"UPDATE evidence_listing_versions SET {field}=?", (value,))
        assert private_v5.validate_private_v5_image(db) == 1


@pytest.mark.parametrize(("field", "value", "position"), [
    ("currency", "USD\x00invalid", 5),
    ("mic", "XNAS\x00invalid", 4),
    ("currency", "\x00SD", 5),
    ("mic", "XNAS\x00", 4),
    ("currency", "\uFF35SD", 5),
    ("mic", "xnas", 4),
])
def test_rehashed_listing_corruption_fails_semantic_checks(encoded_populated, field, value, position):
    import json

    from riskengine.db.evidence_validation import validate_evidence

    # Recompute the receipt from independently fixed canonical bytes. Bypass
    # only SQL CHECKs for the test corruption. The foreign keys stay valid.
    golden = next(raw for name, raw, _ in GOLDEN if name == "split")
    request = json.loads(golden)
    request[6][position] = value
    digest = sha256(json.dumps(request, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).digest()
    with closing(get_connection(encoded_populated)) as db:
        db.execute("PRAGMA ignore_check_constraints=ON")
        with db:
            db.execute("BEGIN")
            db.execute("PRAGMA defer_foreign_keys=ON")
            db.execute(f"UPDATE evidence_listing_versions SET {field}=?", (value,))
            if field == "mic":
                db.execute("UPDATE evidence_mapping_versions SET mic=?", (value,))
            db.execute("UPDATE evidence_intake_receipts SET fingerprint=?", (digest,))
        db.execute("PRAGMA ignore_check_constraints=OFF")
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(ValueError, match=f"noncanonical_evidence_{field}"):
            validate_evidence(db, lifecycle.read_database_metadata(db).active_write_epoch)


@pytest.mark.parametrize(("table", "field", "value"), [
    ("evidence_listing_versions", "valid_from", "2025-01-01\x00suffix"),
    ("evidence_mapping_versions", "valid_through", "2025-12-31\x00"),
    ("evidence_event_versions", "effective_date", "2025-12-5"),
    ("evidence_observations", "retrieved_at_utc", STAMP + "\x00suffix"),
    ("evidence_observations", "retrieved_at_utc", STAMP.lower()),
    ("evidence_observations", "final_through", "2025-12-05\x00suffix"),
    ("evidence_event_versions", "before_coefficient", "1\x00suffix"),
    ("evidence_event_versions", "before_coefficient", "01"),
    ("evidence_event_versions", "after_coefficient", "9" * 129),
    ("evidence_observations", "observation_key", "OBS1\x00suffix"),
    ("evidence_observations", "observation_key", "k" * 129),
    ("evidence_observations", "closure_reference", "fixture-closed-v1\x00"),
])
def test_related_sql_patterns_reject_malformed_text(encoded_populated, table, field, value):
    with closing(get_connection(encoded_populated)) as db, pytest.raises(sqlite3.IntegrityError, match="CHECK constraint"):
        db.execute(f"UPDATE {table} SET {field}=?", (value,))


@pytest.mark.parametrize(("column", "value", "reason"), [
    ("covered_from", "2025-02-30", "invalid_evidence_calendar_date"),
    ("retrieved_at_utc", "2025-02-30T13:00:00.000000Z", "invalid_evidence_timestamp"),
    ("closure_reference", "\u00E9" * 600, "unrecognized_fixture_closure"),
])
def test_semantic_date_time_and_closure_checks_across_encodings(encoded_populated, column, value, reason):
    with closing(get_connection(encoded_populated)) as db, db:
        db.execute(f"UPDATE evidence_observations SET {column}=?", (value,))
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        with pytest.raises(ERR, match=reason):
            private_v5.validate_private_v5_image(db)


def test_temp_receipt_cannot_mask_corrupt_main(populated):
    with closing(get_connection(populated)) as db:
        db.execute("CREATE TEMP TABLE evidence_intake_receipts AS SELECT * FROM main.evidence_intake_receipts")
        temp_rows = db.execute("SELECT * FROM temp.evidence_intake_receipts").fetchall()
        with db:
            db.execute("UPDATE main.evidence_intake_receipts SET fingerprint=zeroblob(32)")
        assert db.execute("PRAGMA main.integrity_check").fetchone() == ("ok",)
        assert db.execute("PRAGMA main.foreign_key_check").fetchall() == []
        before = populated.read_bytes()
        with pytest.raises(ERR, match="TEMP schema objects"):
            private_v5.validate_private_v5_image(db)
        assert db.execute("SELECT * FROM temp.evidence_intake_receipts").fetchall() == temp_rows
        assert populated.read_bytes() == before
        db.execute("DROP TABLE temp.evidence_intake_receipts")
        with pytest.raises(ERR, match="evidence_fingerprint_mismatch"):
            private_v5.validate_private_v5_image(db)
        assert populated.read_bytes() == before


@pytest.mark.parametrize("table", ["evidence_observations", "corporate_actions"])
def test_rejects_other_temp_shadows_and_accepts_clean_main(populated, table):
    before = populated.read_bytes()
    with closing(get_connection(populated, read_only=True)) as db:
        assert private_v5.validate_private_v5_image(db) == 1
        db.execute(f"CREATE TEMP TABLE {table}(caller_value TEXT)")
        db.execute(f"INSERT INTO temp.{table} VALUES ('keep this')")
        with pytest.raises(ERR, match="TEMP schema objects"):
            private_v5.validate_private_v5_image(db)
        assert db.execute(f"SELECT caller_value FROM temp.{table}").fetchall() == [("keep this",)]
        db.execute(f"DROP TABLE temp.{table}")
        assert private_v5.validate_private_v5_image(db) == 1
    assert populated.read_bytes() == before


def test_rejects_attached_database_without_detaching_it(populated):
    before = populated.read_bytes()
    with closing(get_connection(populated)) as db:
        db.execute("ATTACH DATABASE ':memory:' AS caller")
        db.execute("CREATE TABLE caller.keep(value TEXT)")
        with db:
            db.execute("INSERT INTO caller.keep VALUES ('kept')")
        attached = db.execute("PRAGMA database_list").fetchall()
        with pytest.raises(ERR, match="attached databases"):
            private_v5.validate_private_v5_image(db)
        assert db.execute("PRAGMA database_list").fetchall() == attached
        assert db.execute("SELECT * FROM caller.keep").fetchall() == [("kept",)]
        db.execute("DETACH DATABASE caller")
        assert private_v5.validate_private_v5_image(db) == 1
    assert populated.read_bytes() == before


def test_receipt_epoch_cannot_reopen(image):
    with closing(get_connection(image)) as db, db:
        instrument(db)
        db.execute("INSERT INTO evidence_contract_versions VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)", CONTRACT)
        facts = scope(db)
        observation(db, facts)
        observation(db, facts, sequence=2, epoch=EPOCH2)
        observation(db, facts, sequence=3, epoch=EPOCH1, operation=b"p"*16)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(ERR, match="reopened_evidence_epoch"):
            private_v5.validate_private_v5_image(db)


def test_private_v5_rejects_v3_and_v4_sidecars(tmp_path, v3):
    with pytest.raises(ERR, match="standalone V4"):
        with private_v5.private_v5_image(v3, scratch_root=tmp_path):
            pytest.fail("V3 source yielded private V5 image")
    with private_v4_image(v3, scratch_root=tmp_path) as v4:
        before = v4.read_bytes()
        sidecar = v4.with_name(v4.name + "-journal")
        sidecar.touch()
        with pytest.raises(ERR, match="standalone V4"):
            with private_v5.private_v5_image(v4, scratch_root=tmp_path):
                pytest.fail("source with sidecar yielded private V5 image")
        assert sidecar.is_file() and v4.read_bytes() == before


@pytest.mark.parametrize(("token", "expected"), [
    ("2.0", ("2", 0)), ("2e0", ("2", 0)), ("0002000.00", ("2", 3)),
    ("1e350", ("1", 350)), ("1e-350", ("1", -350)), ("9"*128 + "e-477", ("9"*128, -477)),
])
def test_decimal_components(token, expected):
    assert decimal_component(token) == expected
    assert stored_component(*expected).as_tuple().exponent == expected[1]


@pytest.mark.parametrize("token", ["0", "-1", "+2", "NaN", "1e-479", "1e351", "2"+"0"*128, "1_0", "1e99999",
                                   "9"*128 + "e-478"])
def test_decimal_original_input_limits(token):
    with pytest.raises(ValueError):
        decimal_component(token)


@pytest.mark.parametrize("pair", [("01",0), ("10",0), ("1",479), ("1",-479), ("1",True), ("1\x00",0)])
def test_malformed_stored_decimal_pair(pair):
    with pytest.raises(ValueError, match="noncanonical_decimal_component"):
        stored_component(*pair)


@pytest.mark.parametrize("failure", ["ddl", "semantic", "parity"])
def test_private_transform_rolls_back_before_cleanup(tmp_path, monkeypatch, failure):
    with private_v4_image(scratch_root=tmp_path) as source:
        before = source.read_bytes()
        snapshots = []
        real_closing = private_v5.closing
        from contextlib import contextmanager

        # Inspect the target connection after its transaction context exits,
        # including the exception path, before its workspace is removed.
        @contextmanager
        def inspect_close(resource):
            with real_closing(resource):
                try:
                    yield resource
                finally:
                    if resource.execute("PRAGMA database_list").fetchone()[2].endswith("evidence.db"):
                        snapshots.append((
                            resource.in_transaction,
                            resource.execute("PRAGMA user_version").fetchone()[0],
                            resource.execute("SELECT count(*) FROM sqlite_schema WHERE name LIKE 'evidence_%'").fetchone()[0],
                        ))
        monkeypatch.setattr(private_v5, "closing", inspect_close)
        def stop(*args, **kwargs):
            raise RuntimeError("injected failure")
        if failure == "ddl":
            def partial(staged):
                staged.execute("CREATE TABLE evidence_partial(value INTEGER)")
                stop()
            monkeypatch.setattr(private_v5, "_install_evidence_schema", partial)
        elif failure == "semantic":
            monkeypatch.setattr(private_v5, "validate_private_v5_image", stop)
        else:
            monkeypatch.setattr(lifecycle, "_verify_offline_rows", stop)
        with pytest.raises(RuntimeError, match="injected failure"):
            with private_v5.private_v5_image(source, scratch_root=tmp_path):
                pytest.fail("invalid stage yielded")
        assert snapshots == [(False, 4, 0)]
        assert source.read_bytes() == before and not list(tmp_path.glob("riskengine-private-v5-*"))


def encoded_legacy_fixture(v3, encoded_v3, encoding):
    populate(v3, ((19, 1, "2025-12-05", 2.0),))
    with closing(get_connection(v3, read_only=True)) as donor, closing(get_connection(encoded_v3)) as db, db:
        db.execute(f"PRAGMA encoding='{encoding}'")
        db.executescript(schema_sql(3))
        for table in ("database_metadata", "instruments", "instrument_listings", "instrument_provider_mappings",
                      "portfolios", "cash_flows", "transactions", "prices", "corporate_action_coverage",
                      "corporate_actions", "instrument_catalog_receipts", "operation_receipts"):
            rows = donor.execute(f"SELECT * FROM {table}").fetchall()
            assert rows
            parameters = ", ".join("?" for _ in rows[0])
            insert = f"INSERT INTO {table} VALUES ({parameters})"
            if table == "operation_receipts" and encoding != "UTF-8":
                # Published V4 already forbids financial receipt rows in UTF-16.
                with pytest.raises(sqlite3.IntegrityError, match="operation_kind"):
                    db.executemany(insert, rows)
            else:
                db.executemany(insert, rows)
        assert db.execute("PRAGMA encoding").fetchone() == (encoding,)
    return encoded_v3


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_transform_preserves_legacy_xle_and_accepts_evidence(tmp_path, v3, encoding):
    from riskengine.db.evidence_encoding import canonical_request
    from riskengine.db.evidence_validation import _observation_facts

    encoded_v3 = encoded_legacy_fixture(v3, tmp_path / "encoded-v3.db", encoding)
    with private_v4_image(encoded_v3, scratch_root=tmp_path) as source:
        raw = source.read_bytes()
        assert xle(source) == (5, 10, 500, 50)
        with closing(get_connection(source, read_only=True)) as old:
            validate_private_v4_image(old)
            assert old.execute("PRAGMA encoding").fetchone() == (encoding,)
        with private_v5.private_v5_image(source, scratch_root=tmp_path) as target:
            assert validate(target) == 0 and xle(target) == (5, 10, 500, 50)
            with closing(get_connection(source, read_only=True)) as old, closing(get_connection(target, read_only=True)) as new:
                lifecycle._verify_offline_rows(old, new, 4)
                assert new.execute("PRAGMA encoding").fetchone() == (encoding,)
                assert old.execute("SELECT ratio_bits FROM corporate_action_legacy_members").fetchall() == (
                    new.execute("SELECT ratio_bits FROM corporate_action_legacy_members").fetchall())
            with closing(get_connection(target)) as db, db:
                db.execute("INSERT INTO evidence_contract_versions VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)", CONTRACT)
                facts = scope(db, listing_key="L" * 128, provider_key="P" * 128, symbol="S" * 128)
                expected = observation(db, facts, complete="complete_with_events", closure="fixture-closed-v1",
                                       final="2025-12-31",
                                       events=(split(before=("9" * 128, "-477"), after=("1", "-350")),))
                actual = canonical_request(EPOCH1, OP, 0, **_observation_facts(db, 1))
                assert actual == expected
                assert sha256(actual).hexdigest() == "e3f42cefa091e102a75aad885ae454da24dc87301ca60f76913f20b2929e7791"
            assert validate(target) == 1
            with closing(get_connection(source, read_only=True)) as old, closing(get_connection(target, read_only=True)) as new:
                lifecycle._verify_offline_rows(old, new, 4)
                assert new.execute("PRAGMA encoding").fetchone() == (encoding,)
        assert source.read_bytes() == raw and not target.exists()


def test_refused_by_ordinary_application_boundaries(image, monkeypatch):
    with pytest.raises(ValueError, match="Unsupported schema version"):
        schema_sql(5)
    # Bind the exact filename that the managed write path expects.
    managed = image.with_name(lifecycle.DATABASE_NAME)
    image.rename(managed)
    before = managed.read_bytes()
    authority = ApplicationWrites(managed, "override", protected=True, data_root=str(managed.parent))
    with pytest.raises(ApplicationWriteError), authority.connect():
        pytest.fail("ordinary application writer accepted V5")
    with closing(get_connection(managed, read_only=True)) as db, pytest.raises(PermissionError):
        require_legacy_write(db)
    select(managed, monkeypatch)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        assert request(port, "/ready")[0] == 503
        assert call(port, cookie)[0] == 503
    assert managed.read_bytes() == before


# Literal byte vectors and SHA-256 calculated independently with hashlib
# from the array specification. The fixture encoder is checked against them.
GOLDEN = (
    (
        "empty",
        b'["riskengine.evidence-intake",1,"61616161616161616161616161616161","6f6f6f6f6f6f6f6f6f6f6f6f6f'
        b'6f6f6f","0",["synthetic","d3b3-fixture","1","synthetic","explicit_historical_listing_v1","spli'
        b't_before_trades","fixture_marker_v1","604800"],["1","S1","L","1","XNAS","USD","etf","2025-01-0'
        b'1","2025-12-31"],["synthetic","1","PL","Fix","FIX","2025-01-01","2025-12-31","verified",true],'
        b'["OBS1","2025-01-01","2025-12-31","2025-12-05T13:00:00.000000Z","partial","synthetic",null,nul'
        b'l,false,false,false],[]]',
        "6d9054a1606dcad023a3acbd1ef340cbc78c1e0b1c45388587235b19dc8f6af7",
    ),
    (
        "split",
        b'["riskengine.evidence-intake",1,"61616161616161616161616161616161","6f6f6f6f6f6f6f6f6f6f6f6f6f'
        b'6f6f6f","0",["synthetic","d3b3-fixture","1","synthetic","explicit_historical_listing_v1","spli'
        b't_before_trades","fixture_marker_v1","604800"],["1","S1","L","1","XNAS","USD","etf","2025-01-0'
        b'1","2025-12-31"],["synthetic","1","PL","Fix","FIX","2025-01-01","2025-12-31","verified",true],'
        b'["OBS1","2025-01-01","2025-12-31","2025-12-05T13:00:00.000000Z","partial","synthetic",null,nul'
        b'l,false,false,false],[["split","1","2025-12-05","split",null,["1","0"],["2","0"]]]]',
        "7ca9447c233862867d6b90e80b00aeaa753bb008e79971dbb0088daeaec3821e",
    ),
    (
        "lineage",
        b'["riskengine.evidence-intake",1,"61616161616161616161616161616161","6f6f6f6f6f6f6f6f6f6f6f6f6f'
        b'6f6f6f","0",["synthetic","d3b3-fixture","1","synthetic","explicit_historical_listing_v1","spli'
        b't_before_trades","fixture_marker_v1","604800"],["1","S1","L","1","XNAS","USD","etf","2025-01-0'
        b'1","2025-12-31"],["synthetic","1","PL","Fix","FIX","2025-01-01","2025-12-31","verified",true],'
        b'["OBS1","2025-01-01","2025-12-31","2025-12-05T13:00:00.000000Z","partial","synthetic",null,nul'
        b'l,false,false,false],[["split","1","2025-12-05","split",null,["1","0"],["2","0"]],["split","2"'
        b',"2025-12-05","split","1",["2","0"],["4","0"]],["split","3","2025-12-05","cancellation","2",nu'
        b'll,null]]]',
        "965e2846d42b7a3c5927d6f4413ca2417270a71118e6e58e7587d22958bc7e5e",
    ),
    (
        "provenance",
        b'["riskengine.evidence-intake",1,"61616161616161616161616161616161","6f6f6f6f6f6f6f6f6f6f6f6f6f'
        b'6f6f6f","0",["synthetic","d3b3-fixture","1","synthetic","explicit_historical_listing_v1","spli'
        b't_before_trades","fixture_marker_v1","604800"],["1","S1","L","1","XNAS","USD","etf","2025-01-0'
        b'1","2025-12-31"],["synthetic","1","PL","Fix","FIX","2025-01-01","2025-12-31","verified",true],'
        b'["OBS1","2025-01-01","2025-12-31","2025-12-05T13:00:00.000000Z","partial","synthetic",null,"fi'
        b'xture-closed-v1",true,false,false],[["split","1","2025-12-05","split",null,["1","0"],["2","0"]'
        b']]]',
        "ca85264469c4eba4983e13588d2fad5cafe9f77871f2fcf1cf9ea3a778332817",
    ),
    (
        "exact_components",
        b'["riskengine.evidence-intake",1,"61616161616161616161616161616161","6f6f6f6f6f6f6f6f6f6f6f6f6f'
        b'6f6f6f","0",["synthetic","d3b3-fixture","1","synthetic","explicit_historical_listing_v1","spli'
        b't_before_trades","fixture_marker_v1","604800"],["1","S1","L","1","XNAS","USD","etf","2025-01-0'
        b'1","2025-12-31"],["synthetic","1","PL","Fix","FIX","2025-01-01","2025-12-31","verified",true],'
        b'["OBS1","2025-01-01","2025-12-31","2025-12-05T13:00:00.000000Z","partial","synthetic",null,nul'
        b'l,false,false,false],[["split","1","2025-12-05","split",null,["2","0"],["4","0"]]]]',
        "3176d1bbf3b3aa06f13cc51fac8ab68c1cf184f2ae0d53422a4471353c064a62",
    ),
    (
        "historical",
        b'["riskengine.evidence-intake",1,"62626262626262626262626262626262","6f6f6f6f6f6f6f6f6f6f6f6f6f'
        b'6f6f6f","0",["synthetic","d3b3-fixture","1","synthetic","explicit_historical_listing_v1","spli'
        b't_before_trades","fixture_marker_v1","604800"],["1","S1","L","1","XNAS","USD","etf","2025-01-0'
        b'1","2025-12-31"],["synthetic","1","PL","Fix","FIX","2025-01-01","2025-12-31","verified",true],'
        b'["OBS1","2025-01-01","2025-12-31","2025-12-05T13:00:00.000000Z","partial","synthetic",null,nul'
        b'l,false,false,false],[["split","1","2025-12-05","split",null,["1","0"],["2","0"]]]]',
        "77a923bc88d5d82e2ba5facc00f116b4fb285e1cb43ebf9f60bf3008c472b71c",
    ),
)


@pytest.mark.parametrize(("case", "expected", "digest"), GOLDEN)
def test_fixed_request_vectors(image, case, expected, digest):
    from riskengine.db.evidence_encoding import canonical_request
    from riskengine.db.evidence_validation import _observation_facts

    base = split()
    correction = split("2", "1", ("2", "0"), ("4", "0"))
    tombstone = ("split", "3", "2025-12-05", "cancellation", "2", None, None)
    events = {
        "empty": (),
        "lineage": (base, correction, tombstone),
        "exact_components": (split(before=("2", "0"), after=("4", "0")),),
    }.get(case, (base,))
    epoch = EPOCH2 if case == "historical" else EPOCH1
    with closing(get_connection(image)) as db, db:
        instrument(db)
        db.execute("INSERT INTO evidence_contract_versions VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)", CONTRACT)
        supplied = observation(db, scope(db), epoch=epoch, events=events,
                               closure="fixture-closed-v1" if case == "provenance" else None,
                               flags=(case == "provenance", False, False))
        assert supplied == expected and sha256(expected).hexdigest() == digest
        facts = _observation_facts(db, 1)
        assert canonical_request(epoch, OP, 0, **facts) == expected
        assert canonical_request(epoch, OP, 0, **(facts | {"events": facts["events"][::-1]})) == expected
        if case == "split":
            for spelling in ("2.00", "2e0", "20e-1"):
                equivalent = (*facts["events"][0][:-1], decimal_component(spelling))
                assert canonical_request(epoch, OP, 0, **(facts | {"events": (equivalent,)})) == expected
            exact = (*facts["events"][0][:-1], decimal_component("2.00000000000000000001"))
            assert float(stored_component(*exact[-1])) == 2.0
            assert canonical_request(epoch, OP, 0, **(facts | {"events": (exact,)})) != expected
        assert private_v5.validate_private_v5_image(db) == 1


@pytest.mark.parametrize("fault", ["missing", "cycle", "branches", "lineage_limit", "observation_limit"])
def test_invalid_observation_lineage_and_work_bounds(populated, fault):
    with closing(get_connection(populated)) as db, db:
        if fault in ("missing", "cycle", "branches"):
            for version in ("2", "3") if fault == "branches" else ("2",):
                db.execute(
                    "INSERT INTO evidence_event_versions VALUES (1, 'split', ?, '2025-12-05', 'split', '1', '1', 0, '3', 0)",
                    (version,),
                )
                db.execute("INSERT INTO evidence_observation_events VALUES (1,1,'split',?)", (version,))
            if fault == "cycle":
                db.execute("UPDATE evidence_event_versions SET replaces_version='2' WHERE event_version='1'")
            elif fault == "missing":
                db.execute("DELETE FROM evidence_observation_events WHERE event_version='1'")
                # Retain the predecessor through another observation so orphan detection does not mask the defect.
                listing = (1, "S1", "L", "1", "XNAS", "USD", "etf", "2025-01-01", "2025-12-31")
                mapping = ("synthetic", "1", "PL", "Fix", "FIX", "2025-01-01", "2025-12-31", "verified", True)
                observation(db, (listing, mapping), sequence=2, operation=b"p"*16, events=(split(),))
        else:
            limit = 33 if fault == "lineage_limit" else 129
            for index in range(2, limit + 1):
                key = "split" if fault == "lineage_limit" else f"split-{index}"
                prior = str(index - 1) if fault == "lineage_limit" else None
                db.execute(
                    "INSERT INTO evidence_event_versions VALUES (1, ?, ?, '2025-12-05', 'split', ?, '1', 0, '2', 0)",
                    (key, str(index), prior),
                )
                db.execute("INSERT INTO evidence_observation_events VALUES (1,1,?,?)", (key, str(index)))
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        reason = {"lineage_limit": "evidence_lineage_limit", "observation_limit": "evidence_event_limit"}
        with pytest.raises(ERR, match=reason.get(fault, "event_conflict")):
            private_v5.validate_private_v5_image(db)
