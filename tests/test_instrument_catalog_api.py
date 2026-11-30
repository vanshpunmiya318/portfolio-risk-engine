import hashlib
import json
import socket
import sqlite3
from contextlib import closing
from urllib.parse import urlencode

import pytest
from riskengine.api import main
from riskengine.db import lifecycle
from riskengine.db.connection import get_connection
from test_local_access import BROWSER_HOST, ORIGIN, issue_cookie, request, serving
from test_api_cache_policy import request as asgi_request
from managed_fixtures import create_v1


CATALOG = "/api/instruments"


@pytest.fixture
def managed(tmp_path, monkeypatch):
    path = lifecycle.create_database(tmp_path / "managed", schema=2)
    monkeypatch.setenv("RISKENGINE_DB", str(path))
    monkeypatch.delenv("RISKENGINE_DEMO", raising=False)
    return path


def seed(path):
    with closing(get_connection(path)) as connection, connection:
        connection.executemany("INSERT INTO instruments VALUES (?,?,?,?,?,?,?)", [
            (-2, "CASE", "Inherited negative ID", "Stock", "USD", None, "tiingo"),
            (2, " case ", "Name with %_ and café", "  Imported class  ", " gbp ", "", "test"),
            (3, "case", "Different listing not verified", "ETF", "USD", None, "tiingo"),
            (9007199254740993, "WIDE", "Wide identifier", "ETF", "EUR", "Tech", "yahoo_finance"),
        ])


def read(port, cookie, path=CATALOG, **headers):
    status, returned, content = request(port, path, Host=BROWSER_HOST, Cookie=cookie, **headers)
    assert returned["cache-control"] == "no-store"
    return status, returned, json.loads(content)


def test_empty_and_protected_catalog(managed, monkeypatch):
    with serving(monkeypatch) as port:
        assert request(port, CATALOG, Host=BROWSER_HOST)[0] == 401
        cookie = issue_cookie(port)
        assert read(port, cookie, Origin="http://example.invalid")[0] == 403
        status, headers, page = read(port, cookie, Origin=ORIGIN)
        assert status == 200
        assert page == {"instruments": [], "next_cursor": None, "context": headers["x-riskengine-database-context"]}
        assert read(port, cookie, CATALOG + "/1")[2] == {"reason": "instrument_not_found"}


def test_paging_search_exact_metadata_and_no_side_effects(managed, monkeypatch):
    seed(managed)
    before = hashlib.sha256(managed.read_bytes()).digest()
    def unexpected_network(*args, **kwargs):
        pytest.fail("catalog attempted an outbound connection")

    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        # Test HTTP uses a direct local socket. Catalog must never resolve a provider name.
        original = socket.getaddrinfo
        monkeypatch.setattr(socket, "getaddrinfo", lambda host, *args, **kwargs:
                            original(host, *args, **kwargs) if host == "127.0.0.1" else unexpected_network())
        status, _, first = read(port, cookie, CATALOG + "?limit=2")
        assert status == 200
        assert [row["id"] for row in first["instruments"]] == ["-2", "2"]
        assert first["instruments"][0]["id_status"] == "nonpositive"
        cursor = first["next_cursor"]
        status, _, second = read(port, cookie, CATALOG + "?" + urlencode({"limit": 2, "cursor": cursor}))
        assert status == 200
        assert [row["id"] for row in second["instruments"]] == ["3", "9007199254740993"]
        assert second["next_cursor"] is None
        assert read(port, cookie, CATALOG + "/9007199254740993")[2]["instrument"] == second["instruments"][1]
        assert second["instruments"][1]["id_status"] == "outside_js_safe_integer"
        found = read(port, cookie, CATALOG + "?" + urlencode({"q": "  %_ and café  "}))[2]["instruments"]
        assert found == [first["instruments"][1]]
        assert found[0] == {
            "id": "2", "id_status": "safe_integer", "ticker": " case ", "name": "Name with %_ and café",
            "asset_type": "  Imported class  ", "currency": " gbp ", "sector": "", "primary_source": "test",
            "catalog_origin": "inherited_unknown", "listing_identity": "unverified", "metadata_status": "unusual",
        }
        assert not read(port, cookie, CATALOG + "?q=caf%C3%89")[2]["instruments"]
        assert len(read(port, cookie, CATALOG + "?q=CASE")[2]["instruments"]) == 3
        assert not read(port, cookie, CATALOG + "?q=%27%20OR%201%3D1")[2]["instruments"]
        assert read(port, cookie, CATALOG + "?q=case&cursor=" + cursor)[2] == {"reason": "invalid_cursor"}
        assert read(port, cookie, CATALOG + "?cursor=" + cursor[:-1] + ("0" if cursor[-1] != "0" else "1"))[0] == 422
    assert hashlib.sha256(managed.read_bytes()).digest() == before
    assert not any(managed.with_name(managed.name + suffix).exists() for suffix in ("-journal", "-wal", "-shm"))


@pytest.mark.parametrize("suffix,reason", [
    ("?q=" + "a" * 101, "invalid_query"), ("?q=%FF", "invalid_query"),
    ("?q=x&q=y", "invalid_query"), ("?q=%00", "invalid_query"),
    ("?limit=101", "invalid_limit"), ("?limit=0", "invalid_limit"),
    ("?cursor=", "invalid_cursor"), ("?cursor=secret-malformed", "invalid_cursor"),
    ("/0", "invalid_instrument_id"), ("/-1", "invalid_instrument_id"),
    ("/01", "invalid_instrument_id"), ("/1.0", "invalid_instrument_id"),
    ("/9223372036854775808", "invalid_instrument_id"), ("/review", "invalid_instrument_id"),
])
def test_bad_input_has_controlled_response(managed, monkeypatch, suffix, reason):
    with serving(monkeypatch) as port:
        status, _, body = read(port, issue_cookie(port), CATALOG + suffix)
        assert (status, body) == (422, {"reason": reason})


def test_context_fences_the_cursor_and_detail_after_restart(managed, monkeypatch):
    seed(managed)
    with serving(monkeypatch) as port:
        first = read(port, issue_cookie(port), CATALOG + "?limit=1")[2]
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        for path, headers in [
            (CATALOG + "?cursor=" + first["next_cursor"], {}),
            (CATALOG + "/2", {"X-RiskEngine-Database-Context": first["context"]}),
        ]:
            status, returned, body = read(port, cookie, path, **headers)
            assert (status, body) == (409, {"reason": "stale_context"})
            assert returned["x-riskengine-context-changed"] == "1"


def test_v1_adoption_and_legacy_read_only(tmp_path, managed, monkeypatch):
    v1 = create_v1(tmp_path / "v1")
    seed(v1)
    adopted = lifecycle.adopt_database(v1, tmp_path / "adopted")
    monkeypatch.setenv("RISKENGINE_API_MODE", "legacy-read-only")
    for path in (v1, adopted):
        monkeypatch.setenv("RISKENGINE_DB", str(path))
        status, headers, raw = asgi_request(main.app, CATALOG + "/2")
        assert status == 200
        assert dict(headers)[b"cache-control"] == b"no-store"
        assert json.loads(raw)["instrument"]["ticker"] == " case "
        assert asgi_request(main.app, CATALOG, method="POST")[0] == 403


def test_bundled_demo_status_is_evidence_based(monkeypatch):
    monkeypatch.setenv("RISKENGINE_DEMO", "1")
    with serving(monkeypatch) as port:
        status, _, page = read(port, issue_cookie(port))
        assert status == 200 and len(page["instruments"]) == 6
        assert {(row["catalog_origin"], row["listing_identity"], row["primary_source"])
                for row in page["instruments"]} == {("bundled_demo", "simulated", "test")}


def test_default_and_maximum_page_size(managed, monkeypatch):
    with closing(get_connection(managed)) as connection, connection:
        connection.executemany("INSERT INTO instruments VALUES (?, ?, 'Name', 'Equity', 'USD', NULL, 'tiingo')",
                               [(identity, f"T{identity}") for identity in range(1, 102)])
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        assert len(read(port, cookie)[2]["instruments"]) == 25
        page = read(port, cookie, CATALOG + "?limit=100")[2]
        assert [row["id"] for row in page["instruments"]] == [str(i) for i in range(1, 101)]
        last = read(port, cookie, CATALOG + "?cursor=" + page["next_cursor"])[2]
        assert [row["id"] for row in last["instruments"]] == ["101"]
        assert last["next_cursor"] is None


def test_sqlite_id_limits_round_trip_as_text(managed, monkeypatch):
    minimum, maximum = -(2**63), 2**63 - 1
    with closing(get_connection(managed)) as connection, connection:
        connection.executemany("INSERT INTO instruments VALUES (?, ?, 'Name', 'Equity', 'USD', NULL, 'tiingo')",
                               [(minimum, "MIN"), (maximum, "MAX")])
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        first = read(port, cookie, CATALOG + "?limit=1")[2]
        assert first["instruments"][0]["id"] == str(minimum)
        second = read(port, cookie, CATALOG + "?cursor=" + first["next_cursor"])[2]
        assert second["instruments"][0]["id"] == str(maximum)
        assert second["next_cursor"] is None
        assert read(port, cookie, CATALOG + f"/{maximum}")[2]["instrument"] == second["instruments"][0]


def test_context_is_rechecked_at_response_start(managed, monkeypatch):
    seed(managed)
    original = main.database_context
    calls = 0

    def context(state):
        nonlocal calls
        calls += 1
        token, identity = original(state)
        return (token, identity) if calls < 4 else ("f" * 64, identity)

    monkeypatch.setattr(main, "database_context", context)
    with serving(monkeypatch) as port:
        status, headers, body = read(port, issue_cookie(port), CATALOG + "/2")
        assert (status, body) == (409, {"reason": "stale_context"})
        assert headers["x-riskengine-context-changed"] == "1"


def test_unrepresentable_metadata_and_existing_sidecar_are_sanitized(managed, monkeypatch):
    seed(managed)
    with closing(get_connection(managed)) as connection, connection:
        connection.execute("UPDATE instruments SET name=? WHERE id=2", ("private" * 1000,))
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        assert read(port, cookie, CATALOG + "/2")[2] == {"reason": "invalid_catalog_metadata"}
        assert read(port, cookie, CATALOG + "/3")[0] == 200
        journal = managed.with_name(managed.name + "-journal")
        journal.write_bytes(b"preserve evidence")
        status, _, body = read(port, cookie)
        assert (status, body) == (503, {"reason": "database_busy_or_recovery_required"})
        assert journal.read_bytes() == b"preserve evidence"


def test_unsupported_missing_and_wal_targets(tmp_path, monkeypatch):
    monkeypatch.setenv("RISKENGINE_API_MODE", "legacy-read-only")
    monkeypatch.delenv("RISKENGINE_DEMO", raising=False)
    missing, invalid, wal = [tmp_path / name for name in ("missing.db", "invalid.db", "wal.db")]
    invalid.write_bytes(b"private malformed data")
    with closing(sqlite3.connect(wal)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE proof(id INTEGER)")
    for path, reason in ((missing, "catalog_unavailable"), (invalid, "unsupported_database"), (wal, "unsupported_database")):
        monkeypatch.setenv("RISKENGINE_DB", str(path))
        status, headers, raw = asgi_request(main.app, CATALOG)
        assert status == 503
        assert json.loads(raw) == {"reason": reason}
        assert dict(headers)[b"cache-control"] == b"no-store"
        assert not any(path.with_name(path.name + suffix).exists() for suffix in ("-journal", "-wal", "-shm"))
