"""Protected production cash entry and price-independent ledger reads."""

from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from hashlib import sha256
import json
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from riskengine.api.durable_commands import OperationScope, _authorized_engine
from riskengine.api.local_access import LocalAccess
from riskengine.api.portfolio_management import BASE_CURRENCIES, MAX_CLIENT_ID
from riskengine.db.application_transactions import Outcome, TransactionError
from riskengine.db.application_writes import ApplicationWriteError
from riskengine.db.cash_commands import CASH_DEPOSIT, CASH_WITHDRAWAL, recorded_cash_summary
from riskengine.db.lifecycle import (
    DatabaseLifecycleError, FINANCIAL_RECEIPT_VERSIONS, RECEIPT_READ_VERSIONS, read_database_metadata, schema_version,
)


Movement = Literal["deposit", "withdrawal"]
PortfolioId = Annotated[int, Path(gt=0, le=MAX_CLIENT_ID)]
Token32 = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
CalendarText = Annotated[str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
CashReason = Literal[
    "invalid_cash_input", "future_cash_date", "portfolio_unavailable", "unsupported_cash_currency",
    "currency_conflict", "invalid_existing_ledger", "insufficient_cash", "nonfinite_cash",
    "cash_amount_swallowed", "operation_conflict", "stale_context", "recovery_required",
    "storage_unavailable", "lock_contention", "request_denied", "session_required",
    "upgrade_required", "read_only",
]


class CashError(BaseModel):
    reason: CashReason
    attempt_outcome: Outcome | None
    operation_status: Literal["unresolved"] = "unresolved"


class CashSubmission(OperationScope):
    kind: Movement
    amount: Annotated[str, Field(min_length=1, max_length=64)]
    date: CalendarText


class CashReceipt(BaseModel):
    status: Literal["committed"] = "committed"
    operation_id: Token32
    portfolio_id: int
    kind: Movement
    cash_flow_id: str


class CashAbsent(BaseModel):
    status: Literal["absent"] = "absent"
    operation_id: Token32
    portfolio_id: int


class CashBinding(BaseModel):
    context: str
    database_id: Token32
    write_epoch: Token32


class CashAvailability(BaseModel):
    available: bool
    reason: CashReason | None = None
    today: CalendarText
    portfolio_id: int
    currency: str
    binding: CashBinding | None = None
    guidance: str | None = None


class CashSummary(BaseModel):
    status: Literal["available", "unavailable"]
    reason: CashReason | None = None
    portfolio_id: int
    currency: str
    as_of: CalendarText
    cash_balance: float | None = None
    net_external_contributions: float | None = None
    cash_revision: str


class CashRevision(BaseModel):
    portfolio_id: int
    cash_revision: str


def cash_error(status: int, reason: CashReason, outcome: Outcome | None = None):
    error = CashError(reason=reason, attempt_outcome=outcome)
    return JSONResponse(error.model_dump(), status, headers={"Cache-Control": "no-store"})


class CashRoute(APIRoute):
    def get_route_handler(self):
        serve = super().get_route_handler()

        async def route(request: Request):
            try:
                return await serve(request)
            except RequestValidationError:
                # FastAPI's default body would echo submitted financial input.
                return cash_error(422, "invalid_cash_input", "not_started" if request.method == "POST" else None)

        return route


router = APIRouter(prefix="/api/portfolios/{portfolio_id}/cash-flows", route_class=CashRoute)
_ERRORS = {status: {"model": CashError} for status in (400, 401, 403, 404, 409, 422, 503)}


def utc_today():
    return datetime.now(timezone.utc).date()


def _failure(error: TransactionError):
    reason = error.reason
    cause = error.__cause__
    if reason == "authorization_denied" or (reason == "lookup_unavailable" and isinstance(cause, ApplicationWriteError)):
        if isinstance(cause, ApplicationWriteError):
            if cause.reason == "schema_version":
                return cash_error(409, "upgrade_required", error.outcome)
            if cause.reason in ("demo", "historical", "operating_mode", "ineligible_target", "protected_target",
                                "legacy_schema"):
                return cash_error(403, "read_only", error.outcome)
            if cause.reason == "file_identity":
                return cash_error(409, "stale_context", error.outcome)
            return cash_error(503, "storage_unavailable", error.outcome)
        return cash_error(403, "request_denied", error.outcome)
    if reason in ("operation_conflict", "stale_context"):
        return cash_error(409, reason, error.outcome)
    if reason == "portfolio_unavailable":
        return cash_error(404, reason, error.outcome)
    if reason in ("invalid_cash_input", "future_cash_date", "unsupported_cash_currency", "currency_conflict",
                  "invalid_existing_ledger", "insufficient_cash", "nonfinite_cash", "cash_amount_swallowed"):
        return cash_error(422, reason, error.outcome)
    if reason in ("recovery_required", "lock_contention"):
        return cash_error(503, reason, error.outcome)
    return cash_error(503, "storage_unavailable", error.outcome)


def _receipt(operation_id, receipt):
    return CashReceipt(operation_id=operation_id, portfolio_id=receipt.portfolio_id,
                       kind={"cash_deposit": "deposit", "cash_withdrawal": "withdrawal"}[receipt.operation_kind],
                       cash_flow_id=str(receipt.effect_id))


def _guarded_failure(error: HTTPException, attempt):
    return cash_error(error.status_code, "session_required" if error.status_code == 401 else "request_denied", attempt)


@router.post("", response_model=CashReceipt, responses=_ERRORS)
def submit_cash(request: Request, portfolio_id: PortfolioId, payload: CashSubmission):
    try:
        engine, expected, key = _authorized_engine(request, payload, portfolio_id, "POST")
        command = CASH_DEPOSIT if payload.kind == "deposit" else CASH_WITHDRAWAL
        receipt = engine.execute(command, expected=expected, operation_id=key, portfolio_id=portfolio_id,
                                 values={"amount": payload.amount, "date": payload.date})
        return _receipt(payload.operation_id, receipt)
    except TransactionError as error:
        return _failure(error)
    except ValueError:
        return cash_error(422, "invalid_cash_input", "not_started")
    except HTTPException as error:
        return _guarded_failure(error, "not_started")


@router.get("/operations/{operation_id}", response_model=CashReceipt | CashAbsent, responses=_ERRORS)
def cash_status(
    request: Request, portfolio_id: PortfolioId,
    operation_id: Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")],
    context: Annotated[str, Header(alias="X-RiskEngine-Database-Context", pattern=r"^[a-f0-9]{64}$")],
    database_id: Annotated[str, Header(alias="X-RiskEngine-Database-Id", pattern=r"^[a-f0-9]{32}$")],
    write_epoch: Annotated[str, Header(alias="X-RiskEngine-Write-Epoch", pattern=r"^[a-f0-9]{32}$")],
):
    try:
        scope = OperationScope(context=context, database_id=database_id, write_epoch=write_epoch,
                               operation_id=operation_id)
        engine, expected, key = _authorized_engine(request, scope, portfolio_id, "GET")
        receipt = engine.lookup(expected=expected, operation_id=key, portfolio_id=portfolio_id)
        if receipt is None or receipt.operation_kind not in ("cash_deposit", "cash_withdrawal"):
            return CashAbsent(operation_id=operation_id, portfolio_id=portfolio_id)
        return _receipt(operation_id, receipt)
    except TransactionError as error:
        return _failure(error)
    except ValueError:
        return cash_error(422, "invalid_cash_input", "unknown")
    except HTTPException as error:
        return _guarded_failure(error, "unknown")


def revision_digest(*parts):
    return sha256(json.dumps(parts, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def cash_revision(connection, portfolio_id, context, identity):
    """Describe a portfolio's cash history in the caller's read snapshot."""
    binding = context
    if schema_version(connection, application=True) in RECEIPT_READ_VERSIONS:
        metadata = read_database_metadata(connection)
        binding = (identity, metadata.database_id.hex(), metadata.active_write_epoch.hex())
    count, = connection.execute(
        "SELECT COUNT(*) FROM cash_flows WHERE portfolio_id=?", (portfolio_id,),
    ).fetchone()
    return revision_digest("cash-v1", binding, portfolio_id, count)


@contextmanager
def _read_snapshot(request, portfolio_id):
    from riskengine.api.main import database_context, get_connection

    state = request.app.state
    context, identity = database_context(state)
    with closing(get_connection(state.database.path, read_only=True)) as connection:
        connection.execute("BEGIN")
        row = connection.execute("SELECT currency FROM portfolios WHERE id=?", (portfolio_id,)).fetchone()
        if row is None:
            raise TransactionError("portfolio_unavailable", "lookup", "unknown")
        if type(row[0]) is not str:
            raise TransactionError("storage_unavailable", "lookup", "unknown")
        if database_context(state) != (context, identity):
            raise TransactionError("stale_context", "lookup", "unknown")
        yield connection, row[0], context, identity
        if database_context(state) != (context, identity):
            raise TransactionError("stale_context", "lookup", "unknown")


def _read_failure(error):
    if isinstance(error, TransactionError):
        if error.reason == "portfolio_unavailable":
            return cash_error(404, "portfolio_unavailable")
        if error.reason == "stale_context":
            return cash_error(409, "stale_context")
    if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_READONLY_ROLLBACK:
        return cash_error(503, "recovery_required")
    return cash_error(503, "storage_unavailable")


@router.get("/availability", response_model=CashAvailability, responses=_ERRORS)
def cash_availability(request: Request, portfolio_id: PortfolioId):
    try:
        with _read_snapshot(request, portfolio_id) as (connection, currency, context, identity):
            result = CashAvailability(available=False, today=utc_today().isoformat(),
                                      portfolio_id=portfolio_id, currency=currency)
            version = schema_version(connection, application=True)
            if isinstance(request.app.state.local_access, LocalAccess):
                result.reason = request.app.state.probe_cash_writes(identity, version)
            else:
                result.reason = "read_only"
            if result.reason == "upgrade_required":
                result.guidance = "Stop the app and run the supported offline managed database migration."
            elif result.reason is None and currency not in BASE_CURRENCIES:
                result.reason = "unsupported_cash_currency"
            elif result.reason is None:
                metadata = read_database_metadata(connection)
                result.binding = CashBinding(context=context, database_id=metadata.database_id.hex(),
                                             write_epoch=metadata.active_write_epoch.hex())
                result.available = True
            return result
    except ApplicationWriteError as error:
        reason = error.reason
        if reason not in ("recovery_required", "lock_contention"):
            reason = "storage_unavailable"
        return cash_error(503, reason)
    except (TransactionError, DatabaseLifecycleError, HTTPException, OSError, sqlite3.Error) as error:
        return _read_failure(error)


@router.get("/summary", response_model=CashSummary, responses=_ERRORS)
def cash_summary(request: Request, portfolio_id: PortfolioId,
                 as_of: Annotated[str, Query(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]):
    try:
        cutoff = date.fromisoformat(as_of)
        if cutoff.isoformat() != as_of:
            raise ValueError
    except ValueError:
        return cash_error(422, "invalid_cash_input")
    if cutoff > utc_today():
        return cash_error(422, "future_cash_date")
    try:
        with _read_snapshot(request, portfolio_id) as (connection, currency, context, identity):
            revision = cash_revision(connection, portfolio_id, context, identity)

            def select(sql, parameters):
                return connection.execute(sql, parameters).fetchall()

            try:
                external, balance = recorded_cash_summary(select, portfolio_id, currency, as_of)
            except TransactionError as error:
                if error.reason not in ("invalid_existing_ledger", "currency_conflict"):
                    raise
                return CashSummary(status="unavailable", reason=error.reason, portfolio_id=portfolio_id,
                                   currency=currency, as_of=as_of, cash_revision=revision)
            return CashSummary(status="available", portfolio_id=portfolio_id, currency=currency, as_of=as_of,
                               cash_balance=balance, net_external_contributions=external, cash_revision=revision)
    except (TransactionError, DatabaseLifecycleError, HTTPException, OSError, sqlite3.Error) as error:
        return _read_failure(error)


@router.get("/revision", response_model=CashRevision, responses=_ERRORS)
def cash_revision_read(request: Request, portfolio_id: PortfolioId):
    try:
        with _read_snapshot(request, portfolio_id) as (connection, _, context, identity):
            return CashRevision(portfolio_id=portfolio_id,
                                cash_revision=cash_revision(connection, portfolio_id, context, identity))
    except (TransactionError, DatabaseLifecycleError, HTTPException, OSError, sqlite3.Error) as error:
        return _read_failure(error)
