
import hashlib
import hmac
import logging
import secrets
import os
import sqlite3
from threading import Lock
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, asdict
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, Header, HTTPException, Request, Path as ApiPath, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response
from starlette.datastructures import MutableHeaders
from starlette.types import Message, Receive, Scope, Send

from riskengine.api.analysis_models import PerformanceResponse, RiskResponse
from riskengine.api.cash_flows import cash_error, cash_revision, revision_digest, router as cash_router
from riskengine.api.catalog_creation import is_catalog_operation, mutation_error, router as catalog_creation_router
from riskengine.api.instrument_catalog import catalog_error, router as instrument_router
from riskengine.api.allocation_models import AllocationResponse
from riskengine.api.transaction_models import TransactionsResponse
from riskengine.risk.transaction_history import HistoryDataConflict, get_transactions_history
from riskengine.api.report_models import ReportResponse
from riskengine.risk.report_service import get_report_response
from riskengine.risk.report_exports import report_json, report_markdown, report_filename
from riskengine.risk.allocation_service import get_allocation_response
from riskengine.risk.analysis_service import AnalysisInputError, AnalysisPortfolioNotFound
from riskengine.risk.performance_service import (
    get_performance_response, validate_performance_request, PerformanceDataConflict,
    get_risk_response, validate_risk_request,
)
from riskengine.api.holdings_models import HoldingsResponse
from riskengine.api.portfolio_management import (
    BASE_CURRENCIES, MAX_CLIENT_ID, CreatePortfolio, Portfolio, PortfolioList, PreparePortfolio,
    RenamePortfolio, UnsupportedPortfolio,
    create_portfolio, mutation_http_error, rename_portfolio, validate_currency, validate_name,
)
from riskengine.api.mutation_tickets import Command, MutationTickets, TicketResult
from riskengine.api.local_access import LocalAccess, SESSION_PATH, deny, load_local_access
from riskengine.risk.holdings_service import (
    get_holdings_summary, PortfolioNotFound, HoldingsInputError, HoldingsDataConflict,
)

from riskengine.db.application_writes import (
    ApplicationWriteError, ApplicationWrites, require_no_rollback_sidecar, v3_requires_recovery,
)
from riskengine.db.lifecycle import (
    CATALOG_SCHEMA_VERSION, FINANCIAL_RECEIPT_VERSIONS,
    PRIVATE_PROJECTION_SCHEMA_VERSION, SCHEMA_VERSION,
    DatabaseLifecycleError, read_database_metadata, schema_version, validate_v3_image,
)
from riskengine.db.operation_receipts import DurableExecutor
from riskengine.db.application_transactions import TransactionError, TransactionExecutor
from riskengine.db.connection import get_read_only_connection
from riskengine.db.maintenance_lock import application_database_ownership, exists, pending_path, sidecars
from riskengine.db.portfolios import MissingHistoricalPriceError, get_total_portfolio_equity
from riskengine.db.transactions import get_net_cash_flows, has_portfolio_currency_conflict

ROOT = Path(__file__).resolve().parents[3]
logger = logging.getLogger("uvicorn.error")
_v3_validation_lock = Lock()
_validated_v3 = None


def _admit_v3(connection, path, identity):
    global _validated_v3
    if exists(pending_path(path)) or sidecars(path):
        raise DatabaseLifecycleError("V3 requires offline database recovery.")
    if connection.execute("PRAGMA journal_mode").fetchone() != ("delete",):
        raise DatabaseLifecycleError("V3 requires rollback-journal mode.")
    connection.execute("BEGIN")
    try:
        key = (path, identity, connection.execute("PRAGMA schema_version").fetchone(),
               read_database_metadata(connection))
        with _v3_validation_lock:
            if _validated_v3 != key:
                validate_v3_image(connection)
                _validated_v3 = key
    finally:
        connection.rollback()
    info = path.stat()
    if (info.st_dev, info.st_ino) != identity:
        raise DatabaseLifecycleError("The database changed while opening.")


def _admit_v4(connection, path, original):
    from riskengine.db.private_v4 import validate_private_v4_image

    global _validated_v4
    if exists(pending_path(path)) or sidecars(path):
        raise DatabaseLifecycleError("V4 requires offline database recovery.")
    connection.execute("BEGIN")
    try:
        key = (path, original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns,
               original.st_ctime_ns, connection.execute("PRAGMA schema_version").fetchone(),
               read_database_metadata(connection))
        with _v3_validation_lock:
            if _validated_v4 != key:
                validate_private_v4_image(connection)
                _validated_v4 = key
        current = path.stat()
        if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns) != key[1:6]:
            raise DatabaseLifecycleError("The database changed while opening.")
    finally:
        connection.rollback()


_validated_v4 = None


def get_connection(db_path: Path, *, read_only: Literal[True]) -> sqlite3.Connection:
    """Keep the API's existing connection entry point restricted to reads."""
    if read_only is not True:
        raise ValueError("Use the application write boundary for writable connections.")
    info = db_path.stat()
    identity = (info.st_dev, info.st_ino)
    # Inspect the on-disk V3 header before SQLite can initialize WAL sidecars.
    if v3_requires_recovery(db_path):
        raise HTTPException(503, "This database requires offline recovery or uses an unsupported schema.")
    connection = get_read_only_connection(db_path)
    try:
        version = schema_version(connection, application=True)
        if version == CATALOG_SCHEMA_VERSION:
            _admit_v3(connection, db_path, identity)
        elif version == PRIVATE_PROJECTION_SCHEMA_VERSION:
            _admit_v4(connection, db_path, info)
    except DatabaseLifecycleError as error:
        connection.close()
        raise HTTPException(503, "This database requires offline recovery or uses an unsupported schema.") from error
    except BaseException:
        connection.close()
        raise
    return connection


@dataclass(frozen=True)
class DatabaseSelection:
    path: Path
    mode: str


def select_database() -> DatabaseSelection:
    if os.environ.get("RISKENGINE_DEMO") == "1":
        return DatabaseSelection(
            (ROOT / "data" / "demo_portfolio.db").resolve(), "demo"
        )
    override = os.environ.get("RISKENGINE_DB")
    return DatabaseSelection(
        Path(
            override if override is not None
            else ROOT / "data" / "historical_portfolio.db"
        ).expanduser().resolve(),
        "override" if override is not None else "historical",
    )


@asynccontextmanager
async def lifespan(application: FastAPI):
    global _validated_v3, _validated_v4
    with _v3_validation_lock:
        _validated_v3 = None
        _validated_v4 = None
    previous_access = getattr(application.state, "local_access", None)
    previous_transactions = getattr(application.state, "database_transactions", None)
    previous_durable_executor = getattr(application.state, "durable_executor", None)
    previous_probe = getattr(application.state, "probe_cash_writes", None)
    previous_catalog_writes = getattr(application.state, "catalog_writes", None)
    access = load_local_access()
    selection = select_database()
    with application_database_ownership(selection.path):
        application.state.local_access = access
        application.state.database = selection
        writes = ApplicationWrites(
            selection.path, selection.mode, protected=isinstance(access, LocalAccess),
            data_root=os.environ.get("RISKENGINE_WRITE_DATA_ROOT"),
        )
        application.state.database_transactions = TransactionExecutor(writes)
        application.state.catalog_writes = writes
        def probe_cash_writes(identity, version):
            if not writes.managed or writes.denial_reason:
                return "read_only"
            if version == SCHEMA_VERSION:
                writes.probe(identity)
                return "upgrade_required"
            if version not in FINANCIAL_RECEIPT_VERSIONS:
                return "read_only"
            target, _ = writes.probe_receipts(identity)
            require_no_rollback_sidecar(target)
            return None

        application.state.probe_cash_writes = probe_cash_writes
        def durable_executor(*, file_identity, reauthorize):
            return DurableExecutor(writes, file_identity=file_identity, reauthorize=reauthorize)

        application.state.durable_executor = durable_executor
        application.state.mutation_tickets = MutationTickets()
        application.state.database_context_key = secrets.token_bytes(32)
        application.state.database_generation = access.generation if access else secrets.token_urlsafe(16)
        logger.info(
            "Portfolio API module=%s database=%s mode=%s access=read-only",
            Path(__file__).resolve(), selection.path, selection.mode,
        )
        try:
            yield
        finally:
            application.state.local_access = previous_access
            application.state.database_transactions = previous_transactions
            application.state.durable_executor = previous_durable_executor
            application.state.probe_cash_writes = previous_probe
            application.state.catalog_writes = previous_catalog_writes


def database_context(state) -> tuple[str, tuple[int, int]]:
    info = state.database.path.stat()
    if not info.st_ino:
        raise OSError("Database file identity is unavailable.")
    identity = (info.st_dev, info.st_ino)
    context = hmac.new(state.database_context_key, repr(identity).encode(), hashlib.sha256).hexdigest()
    return context, identity


class PortfolioAPI(FastAPI):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await super().__call__(scope, receive, send)
            return

        path = scope["path"]
        root_path = scope.get("root_path", "").rstrip("/")
        if root_path and path.startswith(root_path + "/"):
            path = path[len(root_path):]
        cash_request = path.startswith("/api/portfolios/") and "/cash-flows/" in path + "/"
        instrument_request = (path + "/").startswith("/api/instruments/")
        catalog_operation = is_catalog_operation(path, scope["method"])
        attempt = "not_started" if scope["method"] == "POST" else "unknown" if "/operations/" in path else None
        access = getattr(self.state, "local_access", None)
        if access is None:
            response = (cash_error(503, "storage_unavailable", attempt) if cash_request
                        else mutation_error(503, "storage_unavailable", attempt) if catalog_operation
                        else deny(503, "Local API is not initialized. Start with dev.cmd."))
            await response(scope, receive, send)
            return
        if access is not False:
            local_request = Request(scope)
            rejection = access.guard(local_request, path)
            if rejection is not None:
                if cash_request:
                    status = rejection.status_code
                    rejection = cash_error(status, "session_required" if status == 401 else "request_denied", attempt)
                elif catalog_operation:
                    status = rejection.status_code
                    rejection = mutation_error(status, "session_required" if status == 401 else "request_denied", attempt)
                await rejection(scope, receive, send)
                return
        elif scope["method"] not in {"GET", "HEAD"}:
            response = (cash_error(403, "read_only", attempt) if cash_request
                        else mutation_error(403, "read_only", attempt) if catalog_operation
                        else deny(403, "Legacy API mode is read-only."))
            await response(scope, receive, send)
            return
        expected_context = Request(scope).headers.get("x-riskengine-database-context")
        verify_context = bool(expected_context and path.startswith(("/api/portfolio/", "/api/portfolios/")))
        if verify_context:
            try:
                valid_context = database_context(self.state)[0] == expected_context
            except OSError:
                valid_context = False
            if not valid_context:
                response = (cash_error(409, "stale_context", attempt) if cash_request
                            else deny(409, "The portfolio database context changed. Reload the workspace."))
                response.headers["X-RiskEngine-Context-Changed"] = "1"
                await response(scope, receive, send)
                return
        cache_prefixes = ("/api/",) if access is not False else ("/api/portfolio/", "/api/portfolios/", "/api/instruments/")
        if path != SESSION_PATH and not (path + "/").startswith(cache_prefixes):
            await super().__call__(scope, receive, send)
            return

        # Wrap the ASGI send outside FastAPI's error middleware so generated 500s are covered.
        successful = False
        replaced_response = False

        async def send_no_store(message: Message) -> None:
            nonlocal successful, replaced_response
            if replaced_response:
                return
            catalog_context = (MutableHeaders(scope=message).get("X-RiskEngine-Database-Context")
                               if instrument_request and message["type"] == "http.response.start" else None)
            if (verify_context or catalog_context) and message["type"] == "http.response.start":
                try:
                    valid_context = database_context(self.state)[0] == (catalog_context or expected_context)
                except OSError:
                    valid_context = False
                if not valid_context:
                    replaced_response = True
                    if catalog_operation:
                        response = mutation_error(409, "stale_context", "unknown" if attempt is not None else None)
                    elif instrument_request:
                        response = catalog_error(409, "stale_context")
                    else:
                        response = (cash_error(409, "stale_context", "unknown" if attempt is not None else None) if cash_request
                                    else deny(409, "The portfolio database context changed. Reload the workspace."))
                    response.headers["X-RiskEngine-Context-Changed"] = "1"
                    await response(scope, receive, send)
                    return
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
                successful = message["status"] == 200
            await send(message)
            if access is not False and successful and message["type"] == "http.response.body" and not message.get("more_body"):
                access.confirm_browser(local_request, path)

        await super().__call__(scope, receive, send_no_store)


app = PortfolioAPI(
    title="Portfolio Risk Engine API",
    version="0.1.0",
    lifespan=lifespan,
)
app.include_router(cash_router)
app.include_router(catalog_creation_router)
app.include_router(instrument_router)


@app.get(SESSION_PATH)
def local_session(request: Request):
    access = getattr(request.app.state, "local_access", False)
    return {"generation": access.generation if access else "legacy-read-only"}


@app.get("/api/portfolios", response_model=PortfolioList)
def list_portfolios(request: Request):
    state = request.app.state
    try:
        context, identity = database_context(state)
        with closing(get_connection(state.database.path, read_only=True)) as connection:
            rows = connection.execute("SELECT id, name, currency FROM portfolios ORDER BY id").fetchall()
            read_only_schema = schema_version(connection, application=True) == PRIVATE_PROJECTION_SCHEMA_VERSION
        executor = state.database_transactions
        management_configured = executor.writes_configured and not read_only_schema
        availability = "unavailable"
        if management_configured:
            try:
                executor.probe_portfolios(identity)
                availability = "available"
            except ApplicationWriteError as error:
                availability = "unknown" if error.reason == "connection_failure" else "unavailable"
            except (OSError, sqlite3.Error):
                availability = "unknown"
        if database_context(state) != (context, identity):
            raise OSError("Database changed while reading.")
    except (OSError, sqlite3.Error) as error:
        raise HTTPException(503, "The portfolio directory is unavailable. Refresh to try again.") from error

    supported, unsupported = [], []
    for identity, name, currency in rows:
        if 0 < identity <= MAX_CLIENT_ID:
            supported.append(Portfolio(id=identity, name=name, currency=currency))
        else:
            unsupported.append(UnsupportedPortfolio(
                id=str(identity), reason="nonpositive" if identity <= 0 else "outside_client_range",
            ))
    return PortfolioList(
        portfolios=supported, unsupported=unsupported, context=context,
        generation=state.database_generation, management_configured=management_configured,
        write_availability=availability, supported_currencies=list(BASE_CURRENCIES),
    )


def ticket_session(request: Request) -> tuple[str, str]:
    access = request.app.state.local_access
    if not access or not access.session:
        raise HTTPException(403, "A protected local session is required.")
    return access.generation, hashlib.sha256(access.session.encode()).hexdigest()


def command_for(target: int | None, name: str, currency: str | None) -> Command:
    if (target is None) != (currency is not None):
        raise HTTPException(422, "Creation requires a base currency. Renaming accepts only a name.")
    return target, validate_name(name), validate_currency(currency) if currency is not None else None


@app.post("/api/portfolios/mutations", response_model=TicketResult, status_code=201)
def prepare_portfolio_mutation(request: Request, payload: PreparePortfolio):
    state = request.app.state
    session = ticket_session(request)
    if not state.database_transactions.writes_configured:
        raise HTTPException(403, "Portfolio changes require a writable managed database.")
    try:
        context, identity = database_context(state)
    except OSError as error:
        raise HTTPException(503, "The managed portfolio database is unavailable.") from error
    if payload.context != context:
        raise HTTPException(409, "The portfolio database context changed. Refresh portfolios.")
    command = command_for(payload.target, payload.name, payload.currency)
    # A configured managed location is insufficient to issue tickets for an offline-only schema.
    try:
        with closing(get_connection(state.database.path, read_only=True)) as connection:
            if schema_version(connection, application=True) == PRIVATE_PROJECTION_SCHEMA_VERSION:
                raise HTTPException(403, "Portfolio changes require a writable managed database.")
    except (OSError, sqlite3.Error) as error:
        raise HTTPException(503, "The managed portfolio database is unavailable.") from error
    return state.mutation_tickets.prepare((*session, identity), command)


@app.get("/api/portfolios/mutations/{ticket}", response_model=TicketResult)
def portfolio_mutation_status(request: Request, ticket: Annotated[str, ApiPath(pattern=r"^[A-Za-z0-9_-]{43}$")]):
    return request.app.state.mutation_tickets.inspect(ticket, ticket_session(request))[0]


@app.post("/api/portfolios/mutations/{ticket}/close", response_model=TicketResult)
def close_portfolio_mutation(request: Request, ticket: Annotated[str, ApiPath(pattern=r"^[A-Za-z0-9_-]{43}$")]):
    return request.app.state.mutation_tickets.inspect(ticket, ticket_session(request), close=True)[0]


def execute_portfolio_mutation(request: Request, ticket: str | None, command: Command) -> TicketResult:
    session = ticket_session(request)
    state = request.app.state
    if not state.database_transactions.writes_configured:
        raise HTTPException(403, "Portfolio changes require a writable managed database.")
    if not ticket or len(ticket) != 43:
        raise HTTPException(422, "A prepared portfolio mutation ticket is required.")
    try:
        _, identity = database_context(state)
    except OSError as error:
        raise HTTPException(503, "The managed portfolio database is unavailable.") from error

    registry = state.mutation_tickets
    result, claimed = registry.inspect(ticket, session, command=command, identity=identity)
    if not claimed:
        return result

    target, name, currency = command

    portfolio = None

    def operation(transaction):
        nonlocal portfolio
        row = (create_portfolio(transaction, name, currency) if currency is not None
               else rename_portfolio(transaction, target, name))
        portfolio = Portfolio(id=row[0], name=row[1], currency=row[2])
        return row

    result = TicketResult(ticket=ticket, outcome="unknown")
    try:
        state.database_transactions.run_portfolio(operation, expected_identity=identity)
        result = TicketResult(ticket=ticket, outcome="committed", portfolio=portfolio)
    except TransactionError as error:
        failure = mutation_http_error(error)
        detail = failure.detail
        if error.outcome == "committed" and portfolio is not None:
            result = TicketResult(ticket=ticket, outcome="committed", portfolio=portfolio)
        else:
            result = TicketResult(ticket=ticket, outcome="unknown" if error.outcome == "committed" else error.outcome,
                                  reason=detail if isinstance(detail, str) else detail["message"],
                                  http_status=failure.status_code)
    finally:
        registry.finish(result)
    return result


@app.post("/api/portfolios", response_model=TicketResult, status_code=201)
def add_managed_portfolio(request: Request, payload: CreatePortfolio, response: Response,
                          x_riskengine_ticket: Annotated[str | None, Header()] = None):
    result = execute_portfolio_mutation(request, x_riskengine_ticket, command_for(None, payload.name, payload.currency))
    response.status_code = result.http_status or (201 if result.outcome == "committed" else 200)
    return result


@app.patch("/api/portfolios/{portfolio_id}", response_model=TicketResult)
def rename_managed_portfolio(
    request: Request,
    portfolio_id: Annotated[int, ApiPath(gt=0, le=MAX_CLIENT_ID)],
    payload: RenamePortfolio,
    response: Response,
    x_riskengine_ticket: Annotated[str | None, Header()] = None,
):
    result = execute_portfolio_mutation(request, x_riskengine_ticket, command_for(portfolio_id, payload.name, None))
    response.status_code = result.http_status or 200
    return result


@app.get("/api/portfolios/{portfolio_id}/report", response_model=ReportResponse)
def portfolio_report(
    request: Request,
    response: Response,
    portfolio_id: Annotated[int, ApiPath(gt=0, le=9223372036854775807)],
    start_date: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
    end_date: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
    benchmark: Annotated[str, Query(min_length=1)] = "SPY",
    confidence: Annotated[float, Query(gt=0, lt=1, allow_inf_nan=False)] = 0.95,
    revisions: Annotated[Literal["1"] | None, Header(alias="X-RiskEngine-Report-Revisions")] = None,
):
    report, headers = _compose_report(request, portfolio_id, start_date, end_date, benchmark, confidence,
                                      with_revision=revisions == "1")
    response.headers.update(headers)
    return report


@app.get("/api/portfolios/{portfolio_id}/report/export")
def export_portfolio_report(
    request: Request,
    portfolio_id: Annotated[int, ApiPath(gt=0, le=9223372036854775807)],
    format: Annotated[Literal["json", "markdown"], Query()],
    start_date: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
    end_date: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
    benchmark: Annotated[str, Query(min_length=1)] = "SPY",
    confidence: Annotated[float, Query(gt=0, lt=1, allow_inf_nan=False)] = 0.95,
    revisions: Annotated[Literal["1"] | None, Header(alias="X-RiskEngine-Report-Revisions")] = None,
    expected_revision: Annotated[str | None, Header(alias="X-RiskEngine-Expected-Report-Revision",
                                                     pattern=r"^[a-f0-9]{64}$")] = None,
):
    report, headers = _compose_report(request, portfolio_id, start_date, end_date, benchmark, confidence,
                                      with_revision=revisions == "1" or expected_revision is not None)
    if expected_revision is not None and headers["X-RiskEngine-Report-Revision"] != expected_revision:
        raise HTTPException(409, detail={"reason": "report_revision_mismatch"})
    content = report_json(report) if format == "json" else report_markdown(report)
    headers["Content-Disposition"] = f'attachment; filename="{report_filename(report, format)}"'
    return Response(content=content,
                    media_type="application/json" if format == "json" else "text/markdown",
                    headers=headers)


def _compose_report(request, portfolio_id, start_date, end_date, benchmark, confidence, *, with_revision=False):
    """Shared validation/error mapping and single snapshot, without internal HTTP."""
    try:
        validate_risk_request(start_date, end_date, benchmark, confidence)
        db_path = request.app.state.database.path
        if not db_path.is_file():
            raise HTTPException(status_code=404, detail="Portfolio database not found")
        if with_revision:
            context, identity = database_context(request.app.state)
        with closing(get_connection(db_path, read_only=True)) as connection:
            connection.execute("BEGIN")
            report = get_report_response(connection, portfolio_id, start_date, end_date, benchmark, confidence)
            if not with_revision:
                return report, {}
            revision = cash_revision(connection, portfolio_id, context, identity)
            if database_context(request.app.state) != (context, identity):
                raise HTTPException(409, detail={"reason": "report_revision_mismatch"})
            artifact = revision_digest("report-v1", revision, portfolio_id, start_date, end_date, benchmark,
                                       confidence, report_json(report))
            return report, {"X-RiskEngine-Cash-Revision": revision, "X-RiskEngine-Report-Revision": artifact}
    except (AnalysisPortfolioNotFound, PortfolioNotFound) as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except (AnalysisInputError, HoldingsInputError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except PerformanceDataConflict as error:
        raise HTTPException(status_code=409, detail=jsonable_encoder([asdict(issue) for issue in error.issues])) from error
    except HoldingsDataConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except (OSError, sqlite3.Error) as error:
        raise HTTPException(503, detail={"reason": "storage_unavailable"}) from error


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.get("/ready")
def readiness_check(request: Request):
    try:
        with closing(get_connection(request.app.state.database.path, read_only=True)) as connection:
            connection.execute("BEGIN")
            # Resolve columns used by the serving API. Empty tables are valid.
            for query in (
                "SELECT id, name, currency FROM portfolios LIMIT 1",
                "SELECT id, ticker, name, currency, sector, primary_source FROM instruments LIMIT 1",
                "SELECT id, portfolio_id, instrument_id, date, transaction_type, quantity, price, currency, source "
                "FROM transactions LIMIT 1",
                "SELECT id, portfolio_id, date, flow_type, amount, currency, source FROM cash_flows LIMIT 1",
                "SELECT instrument_id, date, open, high, low, close, adjusted_close, volume, source, fetched_at "
                "FROM prices LIMIT 1",
                "SELECT id, instrument_id, ex_date, action_type, ratio FROM corporate_actions LIMIT 1",
                "SELECT instrument_id, start_date, end_date, source FROM corporate_action_coverage LIMIT 1",
            ):
                connection.execute(query).fetchone()
    except (OSError, sqlite3.Error) as error:
        raise HTTPException(status_code=503, detail="Configured database is not ready") from error
    return {"status": "ready"}


@app.get("/api/portfolios/{portfolio_id}/holdings", response_model=HoldingsResponse)
def portfolio_holdings(
    request: Request,
    portfolio_id: Annotated[int, ApiPath(gt=0, le=9223372036854775807)],
    as_of_date: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
    max_price_age_days: Annotated[int, Query(
        ge=0, description="Maximum price age in calendar days; 0 requires an exact-date price.",
    )] = 0,
):
    if as_of_date is not None:
        try:
            date.fromisoformat(as_of_date)
        except ValueError:
            raise HTTPException(status_code=422, detail="as_of_date must be a valid YYYY-MM-DD date")
    db_path = request.app.state.database.path
    if not db_path.is_file():
        raise HTTPException(status_code=404, detail="Portfolio database not found")
    try:
        with closing(get_connection(db_path, read_only=True)) as connection:
            connection.execute("BEGIN")  # One consistent read snapshot for every calculation.
            return get_holdings_summary(connection, portfolio_id, as_of_date, max_price_age_days)
    except PortfolioNotFound as error:
        raise HTTPException(status_code=404, detail=str(error))
    except HoldingsInputError as error:
        raise HTTPException(status_code=422, detail=str(error))
    except HoldingsDataConflict as error:
        raise HTTPException(status_code=409, detail=str(error))


@app.get("/api/portfolio/summary")
def portfolio_summary(request: Request):
    return _portfolio_summary(request)


@app.get("/api/portfolios/{portfolio_id}/summary")
def portfolio_summary_by_id(
    request: Request,
    portfolio_id: Annotated[int, ApiPath(gt=0, le=9223372036854775807)],
):
    return _portfolio_summary(request, portfolio_id)


def _portfolio_summary(request: Request, portfolio_id: int | None = None):
    """Share the existing Overview calculations; only portfolio selection differs."""
    db_path = request.app.state.database.path

    if not db_path.is_file():
        raise HTTPException(
            status_code=404,
            detail="Portfolio database not found",
        )

    with closing(get_connection(db_path, read_only=True)) as connection:
        connection.execute("BEGIN")
        portfolio = (
            connection.execute("SELECT id, name, currency FROM portfolios ORDER BY id LIMIT 1")
            if portfolio_id is None else
            connection.execute("SELECT id, name, currency FROM portfolios WHERE id = ?", (portfolio_id,))
        ).fetchone()

        if portfolio is None:
            raise HTTPException(
                status_code=404,
                detail="No portfolio found" if portfolio_id is None else f"Portfolio {portfolio_id} not found",
            )

        portfolio_id, name, currency = portfolio

        as_of_date = connection.execute(
            "SELECT MAX(date) FROM prices"
        ).fetchone()[0]

        if as_of_date is None:
            raise HTTPException(
                status_code=404,
                detail="No market prices available",
            )

        if has_portfolio_currency_conflict(connection, portfolio_id, as_of_date, currency):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Overview totals are unavailable because a trade, instrument, or cash flow "
                    f"uses a currency other than {currency}. No currency conversion was performed."
                ),
            )

        try:
            equity = float(get_total_portfolio_equity(connection, portfolio_id, as_of_date))
        except MissingHistoricalPriceError as error:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Overview totals are unavailable because a required historical security price "
                    f"is missing on or before {as_of_date}."
                ),
            ) from error

        contributions = float(
            get_net_cash_flows(
                connection, portfolio_id, as_of_date
            )
        )

        return {
            "portfolio_id": portfolio_id,
            "name": name,
            "currency": currency,
            "as_of_date": as_of_date,
            "total_equity": equity,
            "net_contributions": contributions,
            "profit_loss": equity - contributions,
        }


@app.get("/api/portfolios/{portfolio_id}/performance", response_model=PerformanceResponse)
def portfolio_performance(
    request: Request,
    portfolio_id: Annotated[int, ApiPath(gt=0, le=9223372036854775807)],
    start_date: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
    end_date: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
    benchmark: Annotated[str, Query(min_length=1)] = "SPY",
):
    try:
        validate_performance_request(start_date, end_date, benchmark)
    except AnalysisInputError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    db_path = request.app.state.database.path
    if not db_path.is_file():
        raise HTTPException(status_code=404, detail="Portfolio database not found")
    try:
        with closing(get_connection(db_path, read_only=True)) as connection:
            connection.execute("BEGIN")
            return get_performance_response(connection, portfolio_id, start_date, end_date, benchmark)
    except AnalysisPortfolioNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except AnalysisInputError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except PerformanceDataConflict as error:
        raise HTTPException(status_code=409, detail=jsonable_encoder([asdict(issue) for issue in error.issues])) from error


@app.get("/api/portfolios/{portfolio_id}/risk", response_model=RiskResponse)
def portfolio_risk(
    request: Request,
    portfolio_id: Annotated[int, ApiPath(gt=0, le=9223372036854775807)],
    start_date: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
    end_date: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
    benchmark: Annotated[str, Query(min_length=1)] = "SPY",
    confidence: Annotated[float, Query(gt=0, lt=1, allow_inf_nan=False)] = 0.95,
):
    try:
        validate_risk_request(start_date, end_date, benchmark, confidence)
    except AnalysisInputError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    db_path = request.app.state.database.path
    if not db_path.is_file():
        raise HTTPException(status_code=404, detail="Portfolio database not found")
    try:
        with closing(get_connection(db_path, read_only=True)) as connection:
            connection.execute("BEGIN")
            return get_risk_response(connection, portfolio_id, start_date, end_date, benchmark, confidence)
    except AnalysisPortfolioNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except AnalysisInputError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except PerformanceDataConflict as error:
        raise HTTPException(status_code=409, detail=jsonable_encoder([asdict(issue) for issue in error.issues])) from error


@app.get("/api/portfolios/{portfolio_id}/allocation", response_model=AllocationResponse)
def portfolio_allocation(
    request: Request,
    portfolio_id: Annotated[int, ApiPath(gt=0, le=9223372036854775807)],
    as_of_date: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}-\d{2}$")] = None,
):
    if as_of_date is not None:
        try:
            date.fromisoformat(as_of_date)
        except ValueError:
            raise HTTPException(status_code=422, detail="as_of_date must be a valid YYYY-MM-DD date")
    db_path = request.app.state.database.path
    if not db_path.is_file():
        raise HTTPException(status_code=404, detail="Portfolio database not found")
    try:
        with closing(get_connection(db_path, read_only=True)) as connection:
            connection.execute("BEGIN")
            return get_allocation_response(connection, portfolio_id, as_of_date)
    except PortfolioNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except HoldingsInputError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except HoldingsDataConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.get("/api/portfolios/{portfolio_id}/transactions", response_model=TransactionsResponse)
def portfolio_transactions(
    request: Request,
    portfolio_id: Annotated[int, ApiPath(gt=0, le=9223372036854775807)],
):
    db_path = request.app.state.database.path
    if not db_path.is_file():
        raise HTTPException(status_code=404, detail="Portfolio database not found")
    try:
        with closing(get_connection(db_path, read_only=True)) as connection:
            connection.execute("BEGIN")
            return get_transactions_history(connection, portfolio_id)
    except PortfolioNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except HistoryDataConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
