from concurrent.futures import ThreadPoolExecutor
from typing import Annotated
from urllib.parse import urlencode

import pytest
from fastapi import Query, Request

from managed_fixtures import create_v1
from riskengine.api import main
from riskengine.api.durable_commands import DurableOutcome, OperationScope, execute_command, lookup_receipt
from riskengine.db import application_transactions
from riskengine.db.lifecycle import adopt_database
from test_local_access import issue_cookie, serving
from test_operation_receipts import COMMAND, KEY, VALUES, context, counts, managed
from test_portfolio_management import call


@pytest.fixture
def adapter(monkeypatch):
    application = main.PortfolioAPI(lifespan=main.lifespan)

    @application.post("/api/test-command/{portfolio_id}")
    def execute(request: Request, portfolio_id: int, operation: OperationScope) -> DurableOutcome:
        return execute_command(request, operation, portfolio_id, COMMAND, VALUES)

    @application.get("/api/test-command/{portfolio_id}")
    def lookup(request: Request, portfolio_id: int, operation: Annotated[OperationScope, Query()]) -> DurableOutcome:
        return lookup_receipt(request, operation, portfolio_id)

    monkeypatch.setattr(main, "app", application)
    return application


def configure(monkeypatch, path, *, managed=True):
    monkeypatch.setenv("RISKENGINE_DB", str(path))
    monkeypatch.delenv("RISKENGINE_DEMO", raising=False)
    monkeypatch.delenv("RISKENGINE_WRITE_DATA_ROOT", raising=False)
    if managed:
        monkeypatch.setenv("RISKENGINE_WRITE_DATA_ROOT", str(path.parent))


def scope(app, path):
    metadata = context(path)
    return {
        "context": main.database_context(app.state)[0],
        "database_id": metadata.database_id.hex(),
        "write_epoch": metadata.active_write_epoch.hex(),
        "operation_id": KEY.hex(),
    }


def post(port, session, operation, portfolio_id=1, **headers):
    return call(port, session, f"/api/test-command/{portfolio_id}", "POST", operation, **headers)


def get(port, cookie, operation, portfolio_id=1):
    return call(port, cookie, f"/api/test-command/{portfolio_id}?{urlencode(operation)}")


def test_protected_replay_conflicts_and_restart(adapter, managed, monkeypatch):
    configure(monkeypatch, managed)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        operation = scope(adapter, managed)
        for headers in ({"Cookie": ""}, {"Cookie": "invalid"}, {"Origin": "http://example.invalid"},
                        {"X-RiskEngine-Request": ""}):
            status, response_headers, _ = post(port, cookie, operation, **headers)
            assert status in (401, 403)
            assert response_headers["cache-control"] == "no-store"
        assert post(port, cookie, operation, 0)[0] == 422
        assert post(port, cookie, operation, 99)[2]["status"] == "rejected"
        for field in ("context", "database_id", "write_epoch"):
            stale = operation | {field: "a" * len(operation[field])}
            result = post(port, cookie, stale)[2]
            assert result["receipt"] is None
            assert result["transaction_outcome"] in ("not_started", "rolled_back")
        assert get(port, cookie, operation)[2] == {
            "status": "absent", "transaction_outcome": None, "receipt": None,
        }
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(lambda _: post(port, cookie, operation), range(2)))
        assert all(status == 200 and headers["cache-control"] == "no-store"
                   and body["status"] == "committed" for status, headers, body in responses)
        assert responses[0][2] == responses[1][2]
        assert post(port, cookie, operation, 2)[2]["status"] == "conflict"
        assert get(port, cookie, operation, 2)[2]["receipt"] is None
    assert counts(managed) == (1, 1)

    with serving(monkeypatch) as port:
        restarted = issue_cookie(port)
        current = scope(adapter, managed)
        assert current == operation | {"context": current["context"]}
        assert current["context"] != operation["context"]
        assert get(port, restarted, operation)[2]["status"] == "stale_context"
        assert get(port, restarted, current)[2] == responses[0][2]
        assert post(port, restarted, current)[2] == responses[0][2]
    assert counts(managed) == (1, 1)


@pytest.mark.parametrize("target", ["v1", "unmanaged"])
def test_ineligible_targets(adapter, managed, tmp_path, monkeypatch, target):
    path = create_v1(tmp_path / "v1") if target == "v1" else managed
    configure(monkeypatch, path, managed=target != "unmanaged")
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        operation = scope(adapter, managed)
        operation["context"] = main.database_context(adapter.state)[0]
        assert post(port, cookie, operation)[2]["status"] == "denied"
        assert get(port, cookie, operation)[2]["receipt"] is None
    assert counts(managed) == (0, 0)


def test_adoption_keeps_receipt_historical(adapter, managed, tmp_path, monkeypatch):
    configure(monkeypatch, managed)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        original = scope(adapter, managed)
        assert post(port, cookie, original)[2]["status"] == "committed"
    adopted = adopt_database(managed, tmp_path / "adopted")
    configure(monkeypatch, adopted)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        fresh = scope(adapter, adopted)
        assert fresh["database_id"] != original["database_id"]
        assert fresh["write_epoch"] != original["write_epoch"]
        assert get(port, cookie, fresh)[2]["status"] == "absent"
        assert get(port, cookie, original | {"context": fresh["context"]})[2]["receipt"] is None
    assert counts(adopted) == counts(managed) == (1, 1)


def test_no_production_adapter(managed, monkeypatch):
    configure(monkeypatch, managed)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        operation = scope(main.app, managed)
        assert post(port, cookie, operation)[0] == 404
        assert get(port, cookie, operation)[0] == 404


def test_session_rechecked_after_write_reservation(adapter, managed, monkeypatch):
    configure(monkeypatch, managed)
    run = application_transactions._run

    def expire_session(connection, operation, **options):
        def expired(tx):
            adapter.state.local_access.session_until = 0
            return operation(tx)

        return run(connection, expired, **options)

    monkeypatch.setattr(application_transactions, "_run", expire_session)
    with serving(monkeypatch) as port:
        cookie = issue_cookie(port)
        status, headers, body = post(port, cookie, scope(adapter, managed))
        assert (status, headers["cache-control"]) == (200, "no-store")
        assert body == {"status": "denied", "transaction_outcome": "rolled_back", "receipt": None}
    assert counts(managed) == (0, 0)
