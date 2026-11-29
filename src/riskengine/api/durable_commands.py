"""Protected integration helpers. This module registers no routes or commands."""

from collections.abc import Mapping
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from riskengine.api.local_access import LocalAccess
from riskengine.db.application_transactions import Outcome, TransactionError
from riskengine.db.lifecycle import DatabaseMetadata
from riskengine.db.operation_receipts import MAX_ID, CommandDefinition, CommittedReceipt


class OperationScope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    context: str = Field(pattern=r"^[a-f0-9]{64}$")
    database_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    write_epoch: str = Field(pattern=r"^[a-f0-9]{32}$")
    operation_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class DurableOutcome(BaseModel):
    status: Literal["committed", "absent", "conflict", "stale_context", "unavailable", "rejected", "denied", "recovery_required"]
    transaction_outcome: Outcome | None = None
    receipt: CommittedReceipt | None = None


def _authorized_engine(request: Request, scope: OperationScope, portfolio_id: int, method: str):
    # Local sessions cover the startup-selected database, without per-user tenancy.
    state = request.app.state
    access = getattr(state, "local_access", None)
    if request.method != method or not isinstance(access, LocalAccess):
        raise HTTPException(403, "Protected local authorization is required.")
    path = request.url.path
    refusal = access.guard(request, path)
    if refusal is not None:
        raise HTTPException(refusal.status_code, "Protected local authorization failed.")
    if type(portfolio_id) is not int or not 0 < portfolio_id <= MAX_ID:
        raise HTTPException(422, "Invalid portfolio scope.")
    from riskengine.api.main import database_context

    try:
        actual, identity = database_context(state)
    except OSError as error:
        raise TransactionError("lookup_unavailable", "acquire", "not_started" if method == "POST" else "unknown") from error
    if scope.context != actual:
        raise TransactionError("stale_context", "acquire", "not_started" if method == "POST" else "unknown")
    expected = DatabaseMetadata(bytes.fromhex(scope.database_id), bytes.fromhex(scope.write_epoch))
    key = bytes.fromhex(scope.operation_id)

    def reauthorize():
        if state.local_access is not access or access.guard(request, path) is not None:
            raise TransactionError("authorization_denied", "operation", "unknown")
        try:
            still_current = database_context(state) == (actual, identity)
        except OSError as error:
            raise TransactionError("lookup_unavailable", "operation", "unknown") from error
        if not still_current:
            raise TransactionError("stale_context", "operation", "unknown")

    return state.durable_executor(file_identity=identity, reauthorize=reauthorize), expected, key


def _failure(error: TransactionError) -> DurableOutcome:
    status = {
        "authorization_denied": "denied", "operation_conflict": "conflict",
        "stale_context": "stale_context", "portfolio_unavailable": "rejected",
        "constraint_violation": "rejected", "validation_rejected": "rejected",
        "recovery_required": "recovery_required",
    }.get(error.reason, "unavailable")
    return DurableOutcome(status=status, transaction_outcome=error.outcome)


def execute_command(request: Request, scope: OperationScope, portfolio_id: int,
                    command: CommandDefinition, values: Mapping) -> DurableOutcome:
    try:
        engine, expected, key = _authorized_engine(request, scope, portfolio_id, "POST")
        receipt = engine.execute(command, expected=expected, operation_id=key, portfolio_id=portfolio_id, values=values)
        return DurableOutcome(status="committed", transaction_outcome="committed", receipt=receipt)
    except TransactionError as error:
        return _failure(error)
    except ValueError as error:
        raise HTTPException(422, "Invalid durable command or scope.") from error


def lookup_receipt(request: Request, scope: OperationScope, portfolio_id: int) -> DurableOutcome:
    try:
        engine, expected, key = _authorized_engine(request, scope, portfolio_id, "GET")
        receipt = engine.lookup(expected=expected, operation_id=key, portfolio_id=portfolio_id)
        if receipt is None:
            return DurableOutcome(status="absent")
        return DurableOutcome(status="committed", transaction_outcome="committed", receipt=receipt)
    except TransactionError as error:
        return _failure(error)
    except ValueError as error:
        raise HTTPException(422, "Invalid durable receipt scope.") from error
