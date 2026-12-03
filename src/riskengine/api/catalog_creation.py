"""Protected catalog creation and reconciliation over the trusted V3 grant."""

from hashlib import sha256
import json
import logging
import re
from typing import Literal

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from riskengine.api.durable_commands import OperationScope
from riskengine.api.local_access import LocalAccess
from riskengine.db.application_transactions import Outcome, TransactionError
from riskengine.db.application_writes import ApplicationWriteError, v3_requires_recovery
from riskengine.db.catalog_commands import InstrumentCreate
from riskengine.db.catalog_receipts import CatalogBinding, CatalogBindingMismatch, CatalogExecutor
from riskengine.db.lifecycle import (
    CATALOG_READ_VERSIONS, CATALOG_SCHEMA_VERSION, DatabaseMetadata, PRIVATE_PROJECTION_SCHEMA_VERSION,
    RECEIPT_SCHEMA_VERSION,
)
from riskengine.db.maintenance_lock import exists, pending_path


PREFIX = "/api/instruments"
AVAILABILITY_PATH = PREFIX + "/creation/availability"
OPERATIONS_PREFIX = PREFIX + "/operations/"
CONTEXT_HEADER = "X-RiskEngine-Database-Context"
REVISION_HEADER = "X-RiskEngine-Catalog-Revision"
BODY_LIMIT = 32 * 1024
_HEX_CONTEXT = re.compile(r"[a-f0-9]{64}")
_SCOPE_FIELDS = ("context", "database_id", "write_epoch", "operation_id")
logger = logging.getLogger(__name__)
CatalogReason = Literal[
    "invalid_command", "invalid_binding", "body_too_large", "unsupported_media_type",
    "session_required", "request_denied", "stale_context", "stale_database_id", "stale_write_epoch",
    "unsupported_schema", "upgrade_required", "read_only", "ineligible_target", "maintenance_required",
    "lock_contention", "recovery_required", "operation_conflict", "listing_conflict",
    "inherited_identity_ambiguous", "instrument_id_exhausted", "allocation_failed", "storage_unavailable",
]


class CatalogMutationError(BaseModel):
    reason: CatalogReason
    attempt_outcome: Outcome | None
    operation_status: Literal["unresolved"] = "unresolved"


class CatalogHTTPBinding(BaseModel):
    context: str
    database_id: str
    write_epoch: str


class CatalogAvailability(BaseModel):
    available: bool
    reason: CatalogReason | None = None
    context: str | None = None
    schema_version: int | None = None
    schema_eligible: bool = False
    binding: CatalogHTTPBinding | None = None
    guidance: str | None = None


class CatalogAcknowledgement(BaseModel):
    status: Literal["committed", "already_exists_exact"]
    operation_id: str
    instrument_id: str


class CatalogReceipt(CatalogAcknowledgement):
    status: Literal["committed"] = "committed"


class CatalogAbsent(BaseModel):
    status: Literal["absent"] = "absent"
    operation_id: str


class Refused(Exception):
    def __init__(self, status: int, reason: CatalogReason):
        self.status, self.reason = status, reason


def is_catalog_operation(path: str, method: str) -> bool:
    return ((method == "POST" and path.rstrip("/") == PREFIX)
            or path.rstrip("/") == AVAILABILITY_PATH or path.startswith(OPERATIONS_PREFIX))


def mutation_error(status: int, reason: CatalogReason, attempt: Outcome | None):
    headers = {"Cache-Control": "no-store"}
    if reason == "stale_context":
        headers["X-RiskEngine-Context-Changed"] = "1"
    return JSONResponse(CatalogMutationError(reason=reason, attempt_outcome=attempt).model_dump(), status, headers)


def catalog_revision(connection, context: str) -> str:
    count, = connection.execute("SELECT COUNT(*) FROM instrument_catalog_receipts").fetchone()
    return sha256(f"riskengine.catalog:1:{context}:{count}".encode("ascii")).hexdigest()


def _has_marker(state):
    try:
        return exists(pending_path(state.database.path))
    except OSError:
        return False


def _unavailable_reason(error, state) -> CatalogReason:
    if _has_marker(state):
        return "maintenance_required"
    if isinstance(error, ApplicationWriteError):
        return {
            "incompatible_schema": "unsupported_schema", "file_identity": "stale_context",
            "demo": "read_only", "protected_target": "ineligible_target",
            "ineligible_target": "ineligible_target", "operating_mode": "read_only",
            "lock_contention": "lock_contention", "recovery_required": "recovery_required",
        }.get(error.reason, "storage_unavailable")
    return "storage_unavailable"


_STATUS_BY_REASON = {
    "session_required": 401, "read_only": 403, "ineligible_target": 403, "request_denied": 403,
    "unsupported_schema": 409, "stale_context": 409, "stale_database_id": 409, "stale_write_epoch": 409,
    "operation_conflict": 409, "listing_conflict": 409, "inherited_identity_ambiguous": 409,
    "instrument_id_exhausted": 409,
}


def _transaction_failure(error: TransactionError, state):
    cause = error.__cause__
    mismatch = error if isinstance(error, CatalogBindingMismatch) else cause
    if isinstance(mismatch, CatalogBindingMismatch):
        reason = mismatch.binding_reason
    elif error.reason in ("stale_context", "operation_conflict", "listing_conflict", "inherited_identity_ambiguous",
                          "instrument_id_exhausted", "lock_contention", "recovery_required"):
        reason = error.reason
    elif error.reason == "authorization_denied" and not isinstance(cause, ApplicationWriteError):
        reason = "request_denied"
    elif error.reason in ("invalid_effect", "constraint_violation"):
        reason = "allocation_failed"
    else:
        reason = _unavailable_reason(cause, state)
    return mutation_error(_STATUS_BY_REASON.get(reason, 503), reason, error.outcome)


def _scope(values):
    try:
        scope = OperationScope.model_validate(values)
        return scope, CatalogBinding(
            DatabaseMetadata(bytes.fromhex(scope.database_id), bytes.fromhex(scope.write_epoch)),
            bytes.fromhex(scope.operation_id),
        )
    except ValueError:
        raise Refused(422, "invalid_binding") from None


def _engine(request: Request, context: str):
    from riskengine.api.main import database_context

    state = request.app.state
    access = state.local_access
    if not isinstance(access, LocalAccess):
        raise Refused(403, "read_only")
    path = request.url.path
    denial = access.guard(request, path)
    if denial is not None:
        raise Refused(denial.status_code, "session_required" if denial.status_code == 401 else "request_denied")
    try:
        current = database_context(state)
    except OSError:
        raise Refused(503, "storage_unavailable") from None
    if context != current[0]:
        raise Refused(409, "stale_context")

    def reauthorize():
        if state.local_access is not access or access.guard(request, path) is not None:
            return False
        try:
            if database_context(state) != current:
                raise TransactionError("stale_context", "operation", "unknown")
        except OSError:
            raise TransactionError("stale_context", "operation", "unknown") from None
        return True

    return CatalogExecutor(state.catalog_writes, file_identity=current[1], reauthorize=reauthorize)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("invalid JSON constant")


async def _body(request: Request):
    media = request.headers.getlist("content-type")
    if len(media) != 1 or not re.fullmatch(r'application/json(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?',
                                            media[0].strip(), re.IGNORECASE):
        raise Refused(415, "unsupported_media_type")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > BODY_LIMIT:
            raise Refused(413, "body_too_large")
        body.extend(chunk)
    try:
        value = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (UnicodeError, ValueError, RecursionError):
        raise Refused(422, "invalid_command") from None
    if not isinstance(value, dict):
        raise Refused(422, "invalid_command")
    return value


def _check_query(request):
    if request.scope["query_string"]:
        raise Refused(422, "invalid_binding")


def _availability(request, response):
    from riskengine.api.main import database_context

    state = request.app.state
    context = None
    version = None
    try:
        _check_query(request)
        context, identity = database_context(state)
        supplied = request.headers.getlist(CONTEXT_HEADER)
        if supplied:
            if len(supplied) != 1 or not _HEX_CONTEXT.fullmatch(supplied[0]):
                raise Refused(422, "invalid_binding")
            if supplied[0] != context:
                raise Refused(409, "stale_context")
        path = state.database.path
        with path.open("rb") as file:
            header = file.read(64)
        if len(header) == 64 and header[:16] == b"SQLite format 3\x00":
            version = int.from_bytes(header[60:64], "big")
        writes = state.catalog_writes
        if _has_marker(state):
            reason, guidance = "maintenance_required", "Inspect and resolve pending offline maintenance."
        elif version in CATALOG_READ_VERSIONS and v3_requires_recovery(path):
            reason, guidance = "recovery_required", "Resolve the database journal state offline."
        elif (version == PRIVATE_PROJECTION_SCHEMA_VERSION or not isinstance(state.local_access, LocalAccess)
              or state.database.mode in ("historical", "demo")):
            reason, guidance = "read_only", None
        elif writes.managed is None:
            reason, guidance = "ineligible_target", "Select an eligible writable managed database."
        elif version == RECEIPT_SCHEMA_VERSION:
            reason, guidance = "upgrade_required", "Stop the app and explicitly migrate the managed V2 database to V3."
        elif version != CATALOG_SCHEMA_VERSION:
            reason, guidance = "unsupported_schema", None
        else:
            metadata = writes.probe_catalog(identity)
            binding = CatalogHTTPBinding(context=context, database_id=metadata.database_id.hex(),
                                         write_epoch=metadata.active_write_epoch.hex())
            response.headers[CONTEXT_HEADER] = context
            return CatalogAvailability(available=True, context=context, schema_version=version,
                                       schema_eligible=True, binding=binding)
    except (OSError, ApplicationWriteError) as error:
        reason, guidance = _unavailable_reason(error, state), None
    if context is not None:
        response.headers[CONTEXT_HEADER] = context
    return CatalogAvailability(available=False, reason=reason, context=context, schema_version=version,
                               schema_eligible=version == CATALOG_SCHEMA_VERSION, guidance=guidance)


router = APIRouter(prefix=PREFIX)
ERRORS = {status: {"model": CatalogMutationError} for status in (400, 401, 403, 409, 413, 415, 422, 503)}


@router.get("/creation/availability", response_model=CatalogAvailability, responses=ERRORS)
def creation_availability(request: Request, response: Response):
    try:
        return _availability(request, response)
    except Refused as error:
        return mutation_error(error.status, error.reason, None)
    except Exception as error:
        logger.error("Catalog availability failed (%s)", type(error).__name__)
        return mutation_error(503, "storage_unavailable", None)


def _create(request, response, scope, binding, command):
    engine = _engine(request, scope.context)
    result = engine.execute(command, binding=binding)
    response.headers[CONTEXT_HEADER] = scope.context
    return CatalogAcknowledgement(status=result.status, operation_id=scope.operation_id,
                                  instrument_id=str(result.instrument_id))


@router.post("", response_model=CatalogAcknowledgement, responses=ERRORS)
async def create_instrument(request: Request, response: Response):
    attempt: Outcome = "not_started"
    try:
        _check_query(request)
        values = await _body(request)
        scope, binding = _scope({key: values.pop(key) for key in _SCOPE_FIELDS if key in values})
        try:
            command = InstrumentCreate.from_fields(values)
        except ValueError:
            raise Refused(422, "invalid_command") from None
        attempt = "unknown"
        return await run_in_threadpool(_create, request, response, scope, binding, command)
    except Refused as error:
        return mutation_error(error.status, error.reason, "not_started")
    except ClientDisconnect:
        return mutation_error(400, "invalid_command", "not_started")
    except TransactionError as error:
        return _transaction_failure(error, request.app.state)
    except Exception as error:
        logger.error("Catalog creation failed (%s)", type(error).__name__)
        return mutation_error(503, "storage_unavailable", attempt)


@router.get("/operations/{operation_id}", response_model=CatalogReceipt | CatalogAbsent, responses=ERRORS)
def operation_status(operation_id: str, request: Request, response: Response):
    try:
        _check_query(request)
        values = {"operation_id": operation_id}
        for field, header in (("context", CONTEXT_HEADER), ("database_id", "X-RiskEngine-Database-Id"),
                              ("write_epoch", "X-RiskEngine-Write-Epoch")):
            tokens = request.headers.getlist(header)
            if len(tokens) != 1:
                raise Refused(422, "invalid_binding")
            values[field] = tokens[0]
        scope, binding = _scope(values)
        result = _engine(request, scope.context).lookup(binding=binding)
        response.headers[CONTEXT_HEADER] = scope.context
        if result is None:
            return CatalogAbsent(operation_id=operation_id)
        return CatalogReceipt(operation_id=operation_id, instrument_id=str(result.instrument_id))
    except Refused as error:
        return mutation_error(error.status, error.reason, "unknown")
    except TransactionError as error:
        return _transaction_failure(error, request.app.state)
    except Exception as error:
        logger.error("Catalog lookup failed (%s)", type(error).__name__)
        return mutation_error(503, "storage_unavailable", "unknown")
