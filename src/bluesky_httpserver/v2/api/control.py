"""Routes of control: who may change the queue and start it."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..store import StoredResponse, Transaction
from .dependencies import OperatePrincipal, ReadPrincipal, ServicesDep
from .errors import error_responses
from .models import ControlRelease, ControlState, ControlTakeover, ControlView
from .preconditions import IDEMPOTENCY_ERRORS, mutation_headers, require_idempotency_key, run_idempotent

router = APIRouter(tags=["control"])


@router.get("/control", response_model=ControlState, responses=error_responses())
async def get_control(services: ServicesDep, principal: ReadPrincipal) -> ControlState:
    """Who holds control, if anyone."""
    # No ETag: changes of control do not bump the queue revision.
    control = await services.store.read(lambda tx: tx.control())
    return ControlState(control=None if control is None else ControlView.from_record(control))


@router.post(
    "/control/claim",
    response_model=ControlView,
    status_code=201,
    responses={
        200: {"model": ControlView, "description": "The caller already held control; nothing changed."},
        **error_responses("invalid_request", *IDEMPOTENCY_ERRORS, "control_held"),
    },
    openapi_extra=mutation_headers(if_match=False),
)
async def claim_control(request: Request, services: ServicesDep, principal: OperatePrincipal) -> JSONResponse:
    """Take control when nobody holds it. Needs the Operate role.

    Only the holder may approve or reject proposals, edit the queue, start a queue execution or acknowledge
    recovery. Control does not expire; it belongs to the principal, so every client acting as the principal shares
    it. If the caller already holds control, the response is 200 with the same grant. Fails with `control_held` if
    someone else holds it.
    """
    key = require_idempotency_key(request)

    async def action(tx: Transaction) -> StoredResponse:
        control, claimed = await tx.claim_control(principal=principal.id, client_id=principal.client_id)
        body = ControlView.from_record(control).model_dump(mode="json")
        return StoredResponse(201 if claimed else 200, body, None)

    return await run_idempotent(request, services, principal, key=key, body=None, revision=None, action=action)


@router.post(
    "/control/release",
    response_model=ControlState,
    responses=error_responses("invalid_request", *IDEMPOTENCY_ERRORS, "control_required"),
    openapi_extra=mutation_headers(if_match=False),
)
async def release_control(
    request: Request, services: ServicesDep, principal: OperatePrincipal, body: ControlRelease | None = None
) -> JSONResponse:
    """Give up the caller's control. Needs the Operate role and control.

    Ends control for every client acting as the caller; what is queued or running stays as it is. A body naming
    `control_uid` releases only that grant, so a client ends only control it claimed: if the caller holds another
    grant, the call fails with `control_required` and nothing changes.
    """
    key = require_idempotency_key(request)

    async def action(tx: Transaction) -> StoredResponse:
        await tx.release_control(
            principal=principal.id,
            client_id=principal.client_id,
            control_uid=None if body is None else body.control_uid,
        )
        return StoredResponse(200, ControlState(control=None).model_dump(mode="json"), None)

    return await run_idempotent(request, services, principal, key=key, body=body, revision=None, action=action)


@router.post(
    "/control/take",
    response_model=ControlView,
    responses=error_responses("invalid_request", *IDEMPOTENCY_ERRORS),
    openapi_extra=mutation_headers(if_match=False),
)
async def take_control(
    request: Request, body: ControlTakeover, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Take control from whoever holds it, with a note saying why. Needs the Operate role.

    The note and the previous holder are recorded in a `control.taken` event; what is queued or running stays as
    it is. If the caller already holds control, nothing changes.
    """
    key = require_idempotency_key(request)

    async def action(tx: Transaction) -> StoredResponse:
        control = await tx.take_control(principal=principal.id, client_id=principal.client_id, note=body.note)
        return StoredResponse(200, ControlView.from_record(control).model_dump(mode="json"), None)

    return await run_idempotent(request, services, principal, key=key, body=body, revision=None, action=action)
