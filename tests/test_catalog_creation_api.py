"""Production catalog HTTP contracts on disposable managed databases."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from http.client import HTTPConnection
import json
from threading import Barrier, Event
from zipfile import ZipFile

import pytest

from managed_fixtures import create_v1
from riskengine.api import main
from riskengine.api.catalog_creation import AVAILABILITY_PATH, BODY_LIMIT, PREFIX, REVISION_HEADER
from riskengine.db import lifecycle, maintenance
from riskengine.db.application_transactions import INSERT_CATALOG_LISTING, Transaction
from riskengine.db.application_writes import ApplicationWrites
from riskengine.db.catalog_receipts import CatalogExecutor
from riskengine.db.maintenance_lock import application_database_ownership, pending_path
from riskengine.db.schema.loader import create_schema
from test_cash_flow_api import availability as cash_availability, lookup as cash_lookup, submit as cash_submit
from test_cash_flow_api import REPORT, REV_HEADERS, revision, summary
from test_catalog_commands import MAX_CATALOG_ID, counts, inherited, read, seed
from test_local_access import BROWSER_HOST, ORIGIN, issue_cookie, serving
from test_portfolio_management import call, execute, prepare
from test_public_v3 import select


FIELDS = dict(venue_mic="XNAS", display_symbol="Ab.c", name=" Café ", asset_type="common_stock",
              currency="USD", sector=None, listing_reference=" evidence ")


@pytest.fixture
def image(tmp_path, monkeypatch):
    path = lifecycle.create_database(tmp_path / "managed")
    select(path, monkeypatch)
    return path


def available(port, cookie):
    code, headers, result = call(port, cookie, AVAILABILITY_PATH)
    assert code == 200 and headers["cache-control"] == "no-store" and result["available"]
    assert result["schema_version"] == 3 and result["schema_eligible"]
    assert result["context"] == result["binding"]["context"] == headers["x-riskengine-database-context"]
    return result["binding"]


def payload(binding, key=1, **fields):
    return binding | {"operation_id": f"{key:032x}"} | FIELDS | fields


def create(port, cookie, data, **headers):
    return call(port, cookie, PREFIX, "POST", data, **headers)


def status(port, cookie, binding, key=1, **overrides):
    headers = dict(zip(
        ("X-RiskEngine-Database-Context", "X-RiskEngine-Database-Id", "X-RiskEngine-Write-Epoch"),
        (binding["context"], binding["database_id"], binding["write_epoch"]), strict=True,
    ))
    return call(port, cookie, f"{PREFIX}/operations/{key:032x}", **(headers | overrides))


def error(response, code, reason, attempt):
    assert response[0] == code, response[2]
    assert response[1]["cache-control"] == "no-store"
    assert response[2] == {"reason": reason, "attempt_outcome": attempt, "operation_status": "unresolved"}


def ack(response, key, identity, result="committed"):
    assert response[0] == 200 and response[1]["cache-control"] == "no-store", response[2]
    assert response[2] == {"status": result, "operation_id": f"{key:032x}", "instrument_id": str(identity)}


def raw_post(port, cookie, body, content_type="application/json"):
    headers = {"Host": BROWSER_HOST, "Cookie": cookie, "Origin": ORIGIN,
               "X-RiskEngine-Request": "1", "Content-Type": content_type}
    with closing(HTTPConnection("127.0.0.1", port, timeout=8)) as client:
        client.request("POST", PREFIX, body=body, headers=headers)
        response = client.getresponse()
        return response.status, dict(response.getheaders()), json.loads(response.read())


def test_create_read_pagination_and_revision(image, monkeypatch):
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        binding = available(port, cookie)
        start = call(port, cookie, PREFIX)[1][REVISION_HEADER.lower()]
        request = payload(binding)
        ack(create(port, cookie, request), 1, 1)
        first_revision = call(port, cookie, PREFIX)[1][REVISION_HEADER.lower()]
        assert first_revision != start
        ack(create(port, cookie, request), 1, 1)
        ack(status(port, cookie, binding), 1, 1)
        omitted = {key: value for key, value in payload(binding, 2).items() if key != "sector"}
        ack(create(port, cookie, omitted), 2, 1, "already_exists_exact")
        assert status(port, cookie, binding, 2)[2] == {"status": "absent", "operation_id": f"{2:032x}"}
        error(create(port, cookie, payload(binding, 2, display_symbol="AB.C")), 409, "listing_conflict", "rolled_back")
        error(create(port, cookie, request | {"name": "Other"}), 409, "operation_conflict", "rolled_back")
        assert call(port, cookie, PREFIX)[1][REVISION_HEADER.lower()] == first_revision
        ack(create(port, cookie, payload(binding, 3, venue_mic="XNYS", asset_type="etf", sector=" Tech ")), 3, 2)
        page = call(port, cookie, PREFIX + "?q=ab.c&limit=1")
        after = page[1][REVISION_HEADER.lower()]
        assert after != first_revision
        item, = page[2]["instruments"]
        assert item == {
            "id": "1", "id_status": "safe_integer", "ticker": "XNAS:AB.C", "name": " Café ",
            "asset_type": "common_stock", "currency": "USD", "sector": None, "primary_source": None,
            "catalog_origin": "manual", "listing_identity": "user_supplied", "metadata_status": "as_recorded",
            "display_symbol": "Ab.c", "venue_mic": "XNAS",
        }
        cursor = page[2]["next_cursor"]
        ack(create(port, cookie, payload(binding, 4, venue_mic="ARCX", asset_type="etf")), 4, 3)
        next_page = call(port, cookie, PREFIX + "?q=ab.c&limit=1&cursor=" + cursor)
        assert next_page[1][REVISION_HEADER.lower()] != after
        assert next_page[2]["instruments"][0]["id"] == "2"
        detail = call(port, cookie, PREFIX + "/2")
        assert detail[2]["instrument"]["sector"] == " Tech "
        assert "listing_reference" not in detail[2]["instrument"]
        assert detail[1][REVISION_HEADER.lower()] == next_page[1][REVISION_HEADER.lower()]
    assert counts(image) == (3, 3, 3)
    for table in ("portfolios", "cash_flows", "transactions", "prices", "corporate_actions",
                  "corporate_action_coverage", "instrument_provider_mappings", "operation_receipts"):
        assert read(image, f"SELECT * FROM {table}") == []


def test_protection_and_strict_transport(image, monkeypatch):
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        binding = available(port, cookie)
        data = payload(binding)
        error(create(port, "", data), 401, "session_required", "not_started")
        error(create(port, cookie, data, Host="invalid.example"), 400, "request_denied", "not_started")
        error(create(port, cookie, data, Origin="https://invalid.example"), 403, "request_denied", "not_started")
        error(create(port, cookie, data, **{"X-RiskEngine-Request": ""}), 403, "request_denied", "not_started")
        error(status(port, "", binding), 401, "session_required", "unknown")
        error(call(port, "", AVAILABILITY_PATH), 401, "session_required", None)
        error(create(port, cookie, data | {"context": "1"*64}), 409, "stale_context", "not_started")
        for token, reason in (("database_id", "stale_database_id"), ("write_epoch", "stale_write_epoch")):
            altered = binding | {token: "a"*32}
            error(create(port, cookie, payload(altered)), 409, reason, "rolled_back")
            error(status(port, cookie, altered), 409, reason, "unknown")
        error(status(port, cookie, binding, **{"X-RiskEngine-Write-Epoch": ""}), 422, "invalid_binding", "unknown")
        for invalid in (b"", b"{", b"[]", b"null", b'"text"', b'{"name":"\xff"}',
                        json.dumps(data).encode()[:-1] + b',"name":"other"}'):
            error(raw_post(port, cookie, invalid), 422, "invalid_command", "not_started")
        error(raw_post(port, cookie, b" "*(BODY_LIMIT+1)), 413, "body_too_large", "not_started")
        error(raw_post(port, cookie, b"{}", "text/plain"), 415, "unsupported_media_type", "not_started")
        for update in ({"name": 5}, {"name": "\ud800"}, {"name": "a\x00"}, {"sector": True}, {"instrument_id": 5},
                       {"ticker": "OTHER"}, {"primary_source": "test"}, {"identity_status": "verified"},
                       {"listing_symbol_key": "ABC"}, {"display_symbol": "-BAD"}, {"asset_type": "bond"},
                       {"currency": "EUR"}, {"venue_mic": "LSE"}, {"listing_reference": "a"*2049}):
            error(create(port, cookie, data | update), 422, "invalid_command", "not_started")
        for update in ({"operation_id": "0"*32}, {"operation_id": "G"*32}, {"database_id": 1}):
            error(create(port, cookie, data | update), 422, "invalid_binding", "not_started")
        assert counts(image) == (0, 0, 0)
        maximum = payload(binding, name="😀"*256, sector="😀"*128, listing_reference="😀"*2048)
        assert len(json.dumps(maximum).encode()) < BODY_LIMIT
        ack(create(port, cookie, maximum), 1, 1)


@pytest.mark.parametrize(("kind", "reason", "schema"), [
    ("v0", "unsupported_schema", 0), ("v1", "unsupported_schema", 1), ("v2", "upgrade_required", 2),
    ("read_only", "ineligible_target", 3), ("demo", "read_only", 0),
    ("invalid", "unsupported_schema", 3), ("future", "unsupported_schema", 4),
])
def test_unavailable_images(tmp_path, image, monkeypatch, kind, reason, schema):
    if kind == "v0":
        folder = tmp_path / "v0"
        folder.mkdir()
        image = folder / "portfolio.db"
        create_schema(image)
        select(image, monkeypatch)
    elif kind in ("v1", "v2"):
        image = (create_v1(tmp_path / "older") if kind == "v1"
                 else lifecycle.create_database(tmp_path / "older", schema=2))
        select(image, monkeypatch)
    elif kind == "read_only":
        select(image, monkeypatch, writable=False)
    elif kind == "demo":
        monkeypatch.setenv("RISKENGINE_DEMO", "1")
    elif kind == "invalid":
        seed(image, "INSERT INTO instruments VALUES (1,'XNAS:Bad','Broken','etf','USD',NULL,NULL,'manual')")
    elif kind == "future":
        seed(image, "PRAGMA user_version=4")
    before = image.read_bytes()
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        response = call(port, cookie, AVAILABILITY_PATH)
        assert response[0] == 200 and not response[2]["available"]
        body = response[2]
        assert (body["reason"], body["schema_version"], body["binding"]) == (reason, schema, None)
        attempt_code = 403 if kind in ("read_only", "demo") else 409
        attempt_reason = "unsupported_schema" if kind == "v2" else reason
        error(create(port, cookie, payload(dict(context=body["context"], database_id="a"*32, write_epoch="b"*32))),
              attempt_code, attempt_reason, "not_started")
    assert image.read_bytes() == before


@pytest.mark.parametrize(("artifact", "reason"), [("marker", "maintenance_required"), ("journal", "recovery_required")])
def test_maintenance_and_journal_artifacts_block_mutation(image, monkeypatch, artifact, reason):
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        binding = available(port, cookie)
        file = pending_path(image) if artifact == "marker" else image.with_name(image.name + "-journal")
        file.write_bytes(b"preserve")
        assert call(port, cookie, AVAILABILITY_PATH)[2]["reason"] == reason
        error(create(port, cookie, payload(binding)), 503, reason, "not_started")
        error(status(port, cookie, binding), 503, reason, "unknown")
        assert file.read_bytes() == b"preserve"


def test_inherited_ambiguity_and_id_exhaustion(image, monkeypatch):
    inherited(image, MAX_CATALOG_ID, " ab.C ")
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        binding = available(port, cookie)
        error(create(port, cookie, payload(binding)), 409, "inherited_identity_ambiguous", "rolled_back")
        error(create(port, cookie, payload(binding, display_symbol="ZZZ")), 409, "instrument_id_exhausted", "rolled_back")
    assert counts(image) == (1, 0, 0)


def test_lost_acknowledgement_restart_and_explicit_replay(image, monkeypatch):
    connect = ApplicationWrites._connect_catalog

    @contextmanager
    def lost_ack(writes, identity):
        with connect(writes, identity) as db:
            yield db
        raise OSError("injected after commit before acknowledgement")

    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        original = available(port, cookie)
        with monkeypatch.context() as patch:
            patch.setattr(ApplicationWrites, "_connect_catalog", lost_ack)
            error(create(port, cookie, payload(original)), 503, "storage_unavailable", "committed")
        assert counts(image) == (1, 1, 1)
        fingerprint, = read(image, "SELECT fingerprint FROM instrument_catalog_receipts")[0]
    with serving(monkeypatch) as port:
        renewed_cookie = issue_cookie(port)
        current = available(port, renewed_cookie)
        assert current["context"] != original["context"]
        assert current == original | {"context": current["context"]}
        error(status(port, renewed_cookie, original), 409, "stale_context", "unknown")
        with application_database_ownership(image, writer=True):
            error(create(port, renewed_cookie, payload(current)), 503, "lock_contention", "not_started")
        ack(status(port, renewed_cookie, current), 1, 1)
        ack(create(port, renewed_cookie, payload(current)), 1, 1)
        error(create(port, renewed_cookie, payload(current, name="Changed")), 409, "operation_conflict", "rolled_back")
        assert read(image, "SELECT fingerprint FROM instrument_catalog_receipts") == [(fingerprint,)]
        assert status(port, renewed_cookie, current, 2)[2] == {"status": "absent", "operation_id": f"{2:032x}"}
        ack(create(port, renewed_cookie, payload(current, 2, display_symbol="NEW")), 2, 2)
    assert counts(image) == (2, 2, 2)


def test_client_disconnect_after_commit(image, monkeypatch):
    committed, release = Event(), Event()
    original = CatalogExecutor.execute

    def pause_ack(executor, command, *, binding):
        result = original(executor, command, binding=binding)
        committed.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(CatalogExecutor, "execute", pause_ack)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        binding = available(port, cookie)
        try:
            with closing(HTTPConnection("127.0.0.1", port, timeout=8)) as client:
                client.request("POST", PREFIX, body=json.dumps(payload(binding)),
                               headers={"Host": BROWSER_HOST, "Cookie": cookie, "Origin": ORIGIN,
                                        "X-RiskEngine-Request": "1", "Content-Type": "application/json"})
                assert committed.wait(5)
        finally:
            release.set()
        ack(status(port, cookie, binding), 1, 1)
    assert counts(image) == (1, 1, 1)


def test_allocation_failure_rolls_back_and_preserves_revision(image, monkeypatch):
    execute_sql = Transaction.execute

    def invalid_listing(tx, sql, parameters=()):
        if sql == INSERT_CATALOG_LISTING:
            parameters = (999, *parameters[1:])
        return execute_sql(tx, sql, parameters)

    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        binding = available(port, cookie)
        command = payload(binding)
        before = call(port, cookie, PREFIX)[1][REVISION_HEADER.lower()]
        with monkeypatch.context() as patch:
            patch.setattr(Transaction, "execute", invalid_listing)
            error(create(port, cookie, command), 503, "allocation_failed", "rolled_back")
        assert status(port, cookie, binding)[2]["status"] == "absent"
        assert call(port, cookie, PREFIX)[1][REVISION_HEADER.lower()] == before
        assert counts(image) == (0, 0, 0)
        ack(create(port, cookie, command), 1, 1)
    assert counts(image) == (1, 1, 1)


@pytest.mark.parametrize(("case", "counts_expected"), [
    ("same", (1, 1, 1)), ("conflict", (1, 1, 1)), ("listing", (1, 1, 1)), ("independent", (2, 2, 2)),
])
def test_concurrent_creation(image, monkeypatch, case, counts_expected):
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        binding = available(port, cookie)
        first = payload(binding)
        second = {
            "same": first, "conflict": first | {"name": "Other"},
            "listing": payload(binding, 2), "independent": payload(binding, 2, display_symbol="NEXT"),
        }[case]
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda data: create(port, cookie, data), (first, second)))
        if case == "conflict":
            accepted, denied = sorted(responses, key=lambda r: r[0])
            ack(accepted, 1, 1)
            error(denied, 409, "operation_conflict", "rolled_back")
        else:
            assert all(result[0] == 200 for result in responses)
            assert {result[2]["status"] for result in responses} == (
                {"committed", "already_exists_exact"} if case == "listing" else {"committed"}
            )
    assert counts(image) == counts_expected


def test_domain_isolation_and_shared_writer_reservation(image, monkeypatch):
    inherited(image, 7, "Unrelated")
    original = read(image, "SELECT * FROM instruments WHERE id=7")
    metadata = read(image, "SELECT * FROM database_metadata")
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        ticket = prepare(port, cookie, "Cash")
        assert execute(port, cookie, ticket, "Cash")[2]["outcome"] == "committed"
        binding = available(port, cookie)
        money = cash_availability(port, cookie)[2]["binding"]
        assert money == binding
        with ThreadPoolExecutor(max_workers=2) as pool:
            catalog = pool.submit(create, port, cookie, payload(binding))
            cash = pool.submit(cash_submit, port, cookie, money, amount="100")
            ack(catalog.result(), 1, 8)
            receipt = cash.result()
        assert receipt[0] == 200
        ack(status(port, cookie, binding), 1, 8)
        assert cash_lookup(port, cookie, money)[2] == receipt[2]
        cash_revision = revision(port, cookie)
        report = call(port, cookie, REPORT, **REV_HEADERS)
        ack(create(port, cookie, payload(binding, 2, display_symbol="NEXT")), 2, 9)
        assert cash_lookup(port, cookie, money, 2)[2]["status"] == "absent"
        assert cash_submit(port, cookie, money, amount="50", key=3)[0] == 200
        assert status(port, cookie, binding, 3)[2]["status"] == "absent"
        assert summary(port, cookie)[2]["cash_balance"] == 150
        changed_revision = revision(port, cookie)
        assert changed_revision != cash_revision
        after_cash_report = call(port, cookie, REPORT, **REV_HEADERS)
        ack(create(port, cookie, payload(binding, 6, display_symbol="REPORT")), 6, 10)
        assert revision(port, cookie) == changed_revision
        after_catalog_report = call(port, cookie, REPORT, **REV_HEADERS)
        for header in ("x-riskengine-cash-revision", "x-riskengine-report-revision"):
            assert after_cash_report[1][header] == after_catalog_report[1][header]
        assert after_cash_report[2] == after_catalog_report[2] and report[0] == 200
        rename = prepare(port, cookie, "Renamed", target=1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            catalog = pool.submit(create, port, cookie, payload(binding, 4, display_symbol="THIRD"))
            portfolio = pool.submit(execute, port, cookie, rename, "Renamed", target=1)
            ack(catalog.result(), 4, 11)
            assert portfolio.result()[2]["portfolio"]["name"] == "Renamed"
        assert summary(port, cookie)[2]["cash_balance"] == 150
    assert counts(image) == (5, 4, 4)
    assert read(image, "SELECT * FROM instruments WHERE id=7") == original
    assert read(image, "SELECT * FROM database_metadata") == metadata
    assert len(read(image, "SELECT * FROM cash_flows")) == len(read(image, "SELECT * FROM operation_receipts")) == 2
    for table in ("transactions", "prices", "corporate_actions", "corporate_action_coverage", "instrument_provider_mappings"):
        assert read(image, f"SELECT * FROM {table}") == []


@pytest.mark.parametrize("changed", ["session", "context"])
def test_reauthorization_inside_writer_reservation(image, monkeypatch, changed):
    connect = ApplicationWrites._connect_catalog

    @contextmanager
    def expire(writes, identity):
        with connect(writes, identity) as db:
            if changed == "session":
                main.app.state.local_access.session_until = 0
            else:
                main.app.state.database_context_key = b"new" * 10
            yield db

    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        binding = available(port, cookie)
        monkeypatch.setattr(ApplicationWrites, "_connect_catalog", expire)
        if changed == "session":
            error(create(port, cookie, payload(binding)), 403, "request_denied", "rolled_back")
        else:
            error(create(port, cookie, payload(binding)), 409, "stale_context", "rolled_back")
    assert counts(image) == (0, 0, 0)


def test_legacy_read_only_transport(image, monkeypatch):
    monkeypatch.setattr(main, "load_local_access", lambda: False)
    with serving(monkeypatch) as port:
        unavailable = call(port, "", AVAILABILITY_PATH)[2]
        assert unavailable["reason"] == "read_only" and unavailable["binding"] is None
        binding = dict(context=unavailable["context"], database_id="a"*32, write_epoch="b"*32)
        error(create(port, "", payload(binding)), 403, "read_only", "not_started")
        error(status(port, "", binding), 403, "read_only", "unknown")
        assert call(port, "", PREFIX)[2]["instruments"] == []
    assert counts(image) == (0, 0, 0)


def test_cold_ownership_initialization_failure_is_controlled(image, monkeypatch):
    # Bypass only startup ownership to exercise truly cold requests through the production router.
    monkeypatch.setattr(main, "application_database_ownership", lambda _: nullcontext())
    publish = lifecycle._publish
    race = Barrier(2, timeout=6)

    def collide(staged, destination):
        if destination.name == ".portfolio-access.lock":
            race.wait()
        return publish(staged, destination)

    monkeypatch.setattr(lifecycle, "_publish", collide)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        binding = available(port, cookie)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: create(port, cookie, payload(binding)), (1, 2)))
        accepted, failed = sorted(responses, key=lambda result: result[0])
        ack(accepted, 1, 1)
        error(failed, 503, "storage_unavailable", "not_started")
        ack(status(port, cookie, binding), 1, 1)
    assert counts(image) == (1, 1, 1)


def test_restore_adoption_and_older_history_fence_http_operations(image, tmp_path, monkeypatch):
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        original = available(port, cookie)
        ack(create(port, cookie, payload(original)), 1, 1)
        old_revision = call(port, cookie, PREFIX)[1][REVISION_HEADER.lower()]
    rows = read(image, "SELECT * FROM instrument_catalog_receipts")
    bundle = maintenance.create_backup(image.parent)
    assert maintenance.verify_backup(bundle).schema_version == 3
    adopted = lifecycle.adopt_database(image, tmp_path / "adopted", schema=3)
    maintenance.restore_backup(bundle, image.parent)
    for path, reason in ((adopted, "stale_database_id"), (image, "stale_write_epoch")):
        select(path, monkeypatch)
        assert read(path, "SELECT * FROM instrument_catalog_receipts") == rows
        with serving(monkeypatch) as port:
            cookie = issue_cookie(port)
            current = available(port, cookie)
            assert (current["database_id"] == original["database_id"]) is (path == image)
            assert current["write_epoch"] != original["write_epoch"]
            prior = original | {"context": current["context"]}
            error(create(port, cookie, payload(prior)), 409, reason, "rolled_back")
            error(status(port, cookie, prior), 409, reason, "unknown")
            assert status(port, cookie, current)[2]["status"] == "absent"
            assert call(port, cookie, PREFIX)[1][REVISION_HEADER.lower()] != old_revision

    older = lifecycle.create_database(tmp_path / "older", schema=2)
    displaced = image.read_bytes()
    result = maintenance.restore_backup(maintenance.create_backup(older.parent), image.parent, upgrade_to_v3=True)
    assert maintenance.verify_backup(result.preserved).schema_version == 3
    with ZipFile(result.preserved) as archive:
        assert archive.read("portfolio.db") == displaced
    assert counts(image) == (0, 0, 0)
    select(image, monkeypatch)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        current = available(port, cookie)
        error(status(port, cookie, original | {"context": current["context"]}), 409, "stale_database_id", "unknown")


def test_same_history_migration_has_no_catalog_receipt(tmp_path, monkeypatch):
    path = lifecycle.create_database(tmp_path / "same-history", schema=2)
    select(path, monkeypatch)
    previous = read(path, "SELECT database_id, active_write_epoch FROM database_metadata")[0]
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        assert call(port, cookie, AVAILABILITY_PATH)[2]["reason"] == "upgrade_required"
        assert REVISION_HEADER.lower() not in call(port, cookie, PREFIX)[1]
    maintenance.migrate_database(path.parent, to_version=3)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        binding = available(port, cookie)
        assert (binding["database_id"], binding["write_epoch"]) == tuple(token.hex() for token in previous)
        assert status(port, cookie, binding)[2]["status"] == "absent"
    assert counts(path) == (0, 0, 0)
