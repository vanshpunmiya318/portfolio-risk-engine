"""Protected local catalog reads."""

from contextlib import closing, contextmanager
import hashlib
import hmac
import re
import sqlite3
from typing import Literal
from urllib.parse import parse_qsl

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from riskengine.api.catalog_creation import REVISION_HEADER, catalog_revision
from riskengine.db.instruments import get_catalog_record, search_catalog
from riskengine.db.lifecycle import CATALOG_SCHEMA_VERSION, DatabaseLifecycleError, schema_version, validate_structure
from riskengine.db.maintenance_lock import sidecars


router = APIRouter(prefix="/api/instruments")
CONTEXT_HEADER = "X-RiskEngine-Database-Context"
SQLITE_MIN, SQLITE_MAX, JS_MAX = -(2**63), 2**63 - 1, 2**53 - 1
DEFAULT_LIMIT, MAX_LIMIT, QUERY_LIMIT = 25, 100, 100
INTEGER = re.compile(r"(?:0|-?[1-9][0-9]{0,18})")
HEX = re.compile(r"[0-9a-f]{64}")


class CatalogInstrument(BaseModel):
    id: str
    id_status: Literal["safe_integer", "outside_js_safe_integer", "nonpositive"]
    ticker: str
    name: str
    asset_type: str
    currency: str
    sector: str | None
    primary_source: Literal["tiingo", "yahoo_finance", "test"] | None
    catalog_origin: Literal["inherited_unknown", "bundled_demo", "manual"]
    listing_identity: Literal["unverified", "simulated", "user_supplied", "stored_verified"]
    metadata_status: Literal["as_recorded", "unusual"]
    display_symbol: str | None = None
    venue_mic: Literal["XNAS", "XNYS", "ARCX"] | None = None


class CatalogPage(BaseModel):
    instruments: list[CatalogInstrument]
    next_cursor: str | None
    context: str


class CatalogDetail(BaseModel):
    instrument: CatalogInstrument
    context: str


class CatalogError(BaseModel):
    reason: str


class CatalogFailure(Exception):
    def __init__(self, status, reason):
        self.status = status
        self.reason = reason


def catalog_error(status, reason):
    headers = {"Cache-Control": "no-store"}
    if reason == "stale_context":
        headers["X-RiskEngine-Context-Changed"] = "1"
    return JSONResponse({"reason": reason}, status_code=status, headers=headers)


def parse_id(value, reason):
    if len(value) > 20 or not INTEGER.fullmatch(value):
        raise CatalogFailure(422, reason)
    identity = int(value)
    if not SQLITE_MIN <= identity <= SQLITE_MAX:
        raise CatalogFailure(422, reason)
    return identity


def parameters(request, allowed):
    # Bound decoded work and reject duplicate parameters instead of silently choosing one.
    if len(request.scope["query_string"]) > 2048:
        raise CatalogFailure(422, "invalid_query")
    try:
        values = parse_qsl(request.scope["query_string"].decode("ascii"), keep_blank_values=True,
                          errors="strict", max_num_fields=len(allowed))
    except (UnicodeError, ValueError):
        raise CatalogFailure(422, "invalid_query") from None
    if len(values) > len(allowed) or any(key not in allowed for key, _ in values):
        raise CatalogFailure(422, "invalid_query")
    result = dict(values)
    if len(result) != len(values):
        raise CatalogFailure(422, "invalid_query")
    return result


def cursor_signature(key, payload, query):
    return hmac.new(key, (payload + "\n" + query).encode(), hashlib.sha256).hexdigest()


def cursor_after(value, context, key, query):
    if value is None:
        return None
    if len(value) > 153:
        raise CatalogFailure(422, "invalid_cursor")
    parts = value.split(".")
    if len(parts) != 4 or parts[0] != "v1" or not all(HEX.fullmatch(parts[i]) for i in (1, 3)):
        raise CatalogFailure(422, "invalid_cursor")
    after = parse_id(parts[2], "invalid_cursor")
    if after == SQLITE_MAX:
        raise CatalogFailure(422, "invalid_cursor")
    if parts[1] != context:
        raise CatalogFailure(409, "stale_context")
    if not hmac.compare_digest(parts[3], cursor_signature(key, ".".join(parts[:3]), query)):
        raise CatalogFailure(422, "invalid_cursor")
    return after


@contextmanager
def catalog_snapshot(request):
    from riskengine.api.main import ROOT, database_context, get_connection

    state = request.app.state
    supplied = request.headers.getlist(CONTEXT_HEADER)
    if supplied and (len(supplied) != 1 or not HEX.fullmatch(supplied[0])):
        raise CatalogFailure(422, "invalid_context")
    context, identity = database_context(state)
    if supplied and supplied[0] != context:
        raise CatalogFailure(409, "stale_context")
    path = state.database.path
    if sidecars(path):
        raise CatalogFailure(503, "database_busy_or_recovery_required")
    # Opening a WAL database with mode=ro can still create WAL/SHM sidecars.
    with path.open("rb") as file:
        header = file.read(20)
    if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        raise CatalogFailure(503, "unsupported_database")
    with closing(get_connection(path, read_only=True)) as connection:
        connection.execute("BEGIN")
        v3 = schema_version(connection, application=True) == CATALOG_SCHEMA_VERSION
        if not v3:
            validate_structure(connection)
        if database_context(state) != (context, identity):
            raise CatalogFailure(409, "stale_context")
        demo = state.database.mode == "demo" and path == ROOT / "data" / "demo_portfolio.db"
        yield connection, context, demo, v3
        if database_context(state) != (context, identity):
            raise CatalogFailure(409, "stale_context")


def instrument(row):
    identity, ticker, name, asset_type, currency, sector, primary_source, demo, *listing = row
    required = (ticker, name, asset_type, currency)
    if primary_source is not None:
        required = (*required, primary_source)
    fields = required if sector is None else (*required, sector)
    if any(type(value) is not str or len(value.encode()) > 4096 for value in fields):
        raise CatalogFailure(503, "invalid_catalog_metadata")
    if primary_source not in ({"tiingo", "yahoo_finance", "test", None} if listing else {"tiingo", "yahoo_finance", "test"}):
        raise CatalogFailure(503, "invalid_catalog_metadata")
    unusual = (any(not value.strip() or any(ord(char) < 32 for char in value) for value in required)
               or ticker != ticker.strip().upper() or not re.fullmatch(r"[A-Z]{3}", currency))
    origin = "bundled_demo" if demo else "inherited_unknown"
    status = "simulated" if demo else "unverified"
    structured = {}
    if listing:
        origin, symbol, venue, identity_status = listing
        structured = {"display_symbol": symbol, "venue_mic": venue}
        status = {"verified": "stored_verified", "user_supplied": "user_supplied", None: "unverified"}[identity_status]
    return CatalogInstrument(
        id=str(identity), id_status=("nonpositive" if identity <= 0 else
                                    "outside_js_safe_integer" if identity > JS_MAX else "safe_integer"),
        ticker=ticker, name=name, asset_type=asset_type, currency=currency, sector=sector,
        primary_source=primary_source, catalog_origin=origin, listing_identity=status,
        metadata_status="unusual" if unusual else "as_recorded",
        **structured,
    )


def read_error(error):
    if isinstance(error, CatalogFailure):
        return catalog_error(error.status, error.reason)
    if isinstance(error, (DatabaseLifecycleError, HTTPException)):
        return catalog_error(503, "unsupported_database")
    if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_READONLY_ROLLBACK:
        return catalog_error(503, "database_busy_or_recovery_required")
    return catalog_error(503, "catalog_unavailable")


ERRORS = {status: {"model": CatalogError} for status in (404, 409, 422, 503)}


@router.get("", response_model=CatalogPage, response_model_exclude_unset=True, responses=ERRORS)
def list_instruments(request: Request, response: Response):
    try:
        values = parameters(request, {"q", "limit", "cursor"})
        query = values.get("q", "")
        limit_text = values.get("limit", str(DEFAULT_LIMIT))
        if len(query) > QUERY_LIMIT or any(ord(char) < 32 for char in query):
            raise CatalogFailure(422, "invalid_query")
        if not re.fullmatch(r"[1-9][0-9]{0,2}", limit_text) or int(limit_text) > MAX_LIMIT:
            raise CatalogFailure(422, "invalid_limit")
        limit = int(limit_text)
        query = query.strip()
        with catalog_snapshot(request) as (connection, context, demo, v3):
            key = request.app.state.database_context_key
            after = cursor_after(values.get("cursor"), context, key, query)
            first_id = SQLITE_MIN if after is None else after + 1
            rows = search_catalog(connection, query, first_id, limit + 1, demo=demo, v3=v3)
            instruments = [instrument(row) for row in rows[:limit]]
            payload = f"v1.{context}.{instruments[-1].id}" if len(rows) > limit else None
            next_cursor = f"{payload}.{cursor_signature(key, payload, query)}" if payload else None
            if v3:
                response.headers[REVISION_HEADER] = catalog_revision(connection, context)
        response.headers[CONTEXT_HEADER] = context
        return CatalogPage(instruments=instruments, next_cursor=next_cursor, context=context)
    except (CatalogFailure, DatabaseLifecycleError, HTTPException, OSError, sqlite3.Error, UnicodeError) as error:
        return read_error(error)


@router.get("/{instrument_id}", response_model=CatalogDetail, response_model_exclude_unset=True, responses=ERRORS)
def instrument_detail(instrument_id: str, request: Request, response: Response):
    try:
        parameters(request, set())
        identity = parse_id(instrument_id, "invalid_instrument_id")
        if identity <= 0:
            raise CatalogFailure(422, "invalid_instrument_id")
        with catalog_snapshot(request) as (connection, context, demo, v3):
            row = get_catalog_record(connection, identity, demo=demo, v3=v3)
            if row is None:
                raise CatalogFailure(404, "instrument_not_found")
            record = instrument(row)
            if v3:
                response.headers[REVISION_HEADER] = catalog_revision(connection, context)
        response.headers[CONTEXT_HEADER] = context
        return CatalogDetail(instrument=record, context=context)
    except (CatalogFailure, DatabaseLifecycleError, HTTPException, OSError, sqlite3.Error, UnicodeError) as error:
        return read_error(error)
