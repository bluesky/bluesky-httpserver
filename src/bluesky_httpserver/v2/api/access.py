"""Routes of access: the caller's identity, and suspensions of identities and client applications."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..store import StoredResponse, Transaction
from .dependencies import AdminPrincipal, AuthenticatedPrincipal, ReadPrincipal, ServicesDep
from .errors import error_responses
from .models import IdentityView, SuspensionLift, SuspensionList, SuspensionRequest, SuspensionView
from .preconditions import IDEMPOTENCY_ERRORS, mutation_headers, require_idempotency_key, run_idempotent

router = APIRouter(tags=["access"])


@router.get("/whoami", response_model=IdentityView, responses=error_responses())
async def whoami(principal: AuthenticatedPrincipal) -> IdentityView:
    """The caller's identity, client application and effective role."""
    return IdentityView.from_principal(principal)


@router.get("/suspensions", response_model=SuspensionList, responses=error_responses())
async def get_suspensions(services: ServicesDep, principal: ReadPrincipal) -> SuspensionList:
    """Every suspended identity and client application, oldest first."""
    records = await services.store.read(lambda tx: tx.suspensions())
    return SuspensionList(suspensions=[SuspensionView.from_record(record) for record in records])


@router.post(
    "/suspensions",
    response_model=SuspensionView,
    status_code=201,
    responses=error_responses("invalid_request", *IDEMPOTENCY_ERRORS, "already_suspended", "cannot_suspend_self"),
    openapi_extra=mutation_headers(if_match=False),
)
async def suspend(
    request: Request, body: SuspensionRequest, services: ServicesDep, principal: AdminPrincipal
) -> JSONResponse:
    """Suspend an identity or a client application, with a note saying why. Needs the Admin role.

    From then on its requests are refused with 403 `suspended`, and its event streams end. Control and pending
    proposals stay as they are. An administrator cannot suspend their own identity or the client application
    they call through.
    """
    key = require_idempotency_key(request)

    async def action(tx: Transaction) -> StoredResponse:
        record = await tx.suspend(
            principal=principal.id,
            client_id=principal.client_id,
            kind=body.kind,
            subject=body.subject,
            note=body.note,
        )
        return StoredResponse(201, SuspensionView.from_record(record).model_dump(mode="json"), None)

    return await run_idempotent(request, services, principal, key=key, body=body, revision=None, action=action)


@router.post(
    "/suspensions/lift",
    response_model=SuspensionList,
    responses=error_responses("invalid_request", *IDEMPOTENCY_ERRORS, "not_found"),
    openapi_extra=mutation_headers(if_match=False),
)
async def lift_suspension(
    request: Request, body: SuspensionLift, services: ServicesDep, principal: AdminPrincipal
) -> JSONResponse:
    """Accept the requests of a suspended identity or client application again. Needs the Admin role.

    Returns the suspensions that remain.
    """
    key = require_idempotency_key(request)

    async def action(tx: Transaction) -> StoredResponse:
        await tx.lift_suspension(
            principal=principal.id, client_id=principal.client_id, kind=body.kind, subject=body.subject
        )
        remaining = SuspensionList(suspensions=[SuspensionView.from_record(r) for r in await tx.suspensions()])
        return StoredResponse(200, remaining.model_dump(mode="json"), None)

    return await run_idempotent(request, services, principal, key=key, body=body, revision=None, action=action)
