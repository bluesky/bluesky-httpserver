"""Routes of the worker environment: holding it closed, reopening it, and destroying it as a last resort.

The controller owns the worker environment; these routes record what operators ask of it, and the worker gateway
carries it out. They take only ``Idempotency-Key``: nothing here edits the queue.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..store import StoredResponse, Transaction
from .dependencies import OperatePrincipal, ReadPrincipal, ServicesDep
from .errors import error_responses
from .models import WorkerDestruction, WorkerView
from .preconditions import IDEMPOTENCY_ERRORS, mutation_headers, require_idempotency_key, run_idempotent

router = APIRouter(tags=["worker"])


def _stored(view: WorkerView, status_code: int = 200) -> StoredResponse:
    return StoredResponse(status_code, view.model_dump(mode="json"), None)


@router.get("/worker", response_model=WorkerView, responses=error_responses())
async def get_worker(services: ServicesDep, principal: ReadPrincipal) -> WorkerView:
    """What operators asked of the worker environment; `GET /ready` reports what RE Manager does."""
    return WorkerView.from_record(await services.store.read(lambda tx: tx.worker()))


@router.post(
    "/worker/close",
    response_model=WorkerView,
    responses=error_responses(*IDEMPOTENCY_ERRORS, "control_required", "execution_active", "dispatch_blocked"),
    openapi_extra=mutation_headers(if_match=False),
)
async def close_worker(request: Request, services: ServicesDep, principal: OperatePrincipal) -> JSONResponse:
    """Hold the worker environment closed for maintenance; the controller closes it once idle and does not
    reopen it. Refused while a queue execution is active or blocked. Needs the Operate role and control."""
    key = require_idempotency_key(request)

    async def action(tx: Transaction) -> StoredResponse:
        return _stored(
            WorkerView.from_record(await tx.close_worker(principal=principal.id, client_id=principal.client_id))
        )

    return await run_idempotent(request, services, principal, key=key, body=None, revision=None, action=action)


@router.post(
    "/worker/open",
    response_model=WorkerView,
    responses=error_responses(*IDEMPOTENCY_ERRORS, "control_required"),
    openapi_extra=mutation_headers(if_match=False),
)
async def open_worker(request: Request, services: ServicesDep, principal: OperatePrincipal) -> JSONResponse:
    """Let the controller reopen the worker environment. Needs the Operate role and control."""
    key = require_idempotency_key(request)

    async def action(tx: Transaction) -> StoredResponse:
        return _stored(
            WorkerView.from_record(await tx.open_worker(principal=principal.id, client_id=principal.client_id))
        )

    return await run_idempotent(request, services, principal, key=key, body=None, revision=None, action=action)


@router.post(
    "/worker/destroy",
    response_model=WorkerView,
    status_code=202,
    responses=error_responses("invalid_request", *IDEMPOTENCY_ERRORS),
    openapi_extra=mutation_headers(if_match=False),
)
async def destroy_worker(
    request: Request, body: WorkerDestruction, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Kill the worker as a last resort, e.g. when a plan hangs and no stop lands. Needs the Operate role;
    control is not needed.

    A running operation becomes `unknown` and dispatch blocks until recovery is acknowledged; the controller then
    reopens the environment unless it is held closed. `worker.destroyed` reports the worker gone.
    """
    key = require_idempotency_key(request)

    async def action(tx: Transaction) -> StoredResponse:
        record = await tx.request_worker_destroy(
            principal=principal.id, client_id=principal.client_id, note=body.note
        )
        return _stored(WorkerView.from_record(record), 202)

    return await run_idempotent(request, services, principal, key=key, body=body, revision=None, action=action)
