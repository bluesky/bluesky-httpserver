"""Routes of proposals: work proposed for the queue, which runs only once an operator approves it.

Proposing, revising and withdrawing need the Propose role but not control, take only ``Idempotency-Key`` and
leave the queue as it is. Rejecting and approving need the Operate role and control; approving appends to the
queue, so it also takes ``If-Match`` and returns the new revision as ``ETag``. Revising, withdrawing and deciding
name the proposal ``version`` they are based on. Operations are validated against the catalog inside the
mutation's transaction, after any replay; approval validates them again, after every other check.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Protocol

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from ..catalog import Catalog, InvalidParameters
from ..store import ProposalState, ProposedOperation, StoredResponse, Transaction
from .dependencies import OperatePrincipal, ProposePrincipal, ReadPrincipal, ServicesDep
from .errors import error_responses, queue_etag
from .models import (
    OperationSubmission,
    ProposalList,
    ProposalRejection,
    ProposalRevision,
    ProposalSubmission,
    ProposalVersion,
    ProposalView,
)
from .preconditions import (
    IDEMPOTENCY_ERRORS,
    expected_revision,
    mutation_headers,
    queue_edit_responses,
    require_idempotency_key,
    run_idempotent,
)

router = APIRouter(tags=["proposals"])

_CATALOG_ERRORS = ("unknown_operation", "invalid_parameters", "catalog_unavailable")
_DECISION_ERRORS = ("not_found", "proposal_not_pending", "stale_proposal")


class _Operation(Protocol):
    @property
    def operation_id(self) -> str: ...

    @property
    def operation_version(self) -> str: ...

    @property
    def parameters(self) -> Mapping[str, Any]: ...


def _descriptor_shas(catalog: Catalog, operations: Sequence[_Operation]) -> list[str]:
    """Validate each operation against ``catalog``; return the hash of each one's descriptor, in order.

    Raises
    ------
    UnknownOperation
        The first operation that is not in the catalog.
    InvalidParameters
        Every parameter problem of every operation, each with its path in the request body, e.g.
        ``$.operations[1].parameters.num``.
    """
    shas: list[str] = []
    errors: list[dict[str, str]] = []
    for index, operation in enumerate(operations):
        try:
            descriptor = catalog.validate(
                operation.operation_id, operation.operation_version, operation.parameters
            )
        except InvalidParameters as exc:
            prefix = f"$.operations[{index}].parameters"
            errors.extend({**error, "path": prefix + error["path"][1:]} for error in exc.errors)
        else:
            shas.append(descriptor.sha256)
    if errors:
        raise InvalidParameters(errors)
    return shas


def _proposed(catalog: Catalog, operations: Sequence[OperationSubmission]) -> list[ProposedOperation]:
    shas = _descriptor_shas(catalog, operations)
    return [
        ProposedOperation(operation.operation_id, operation.operation_version, operation.parameters, sha)
        for operation, sha in zip(operations, shas, strict=True)
    ]


def _stored(view: ProposalView, status_code: int = 200) -> StoredResponse:
    return StoredResponse(status_code, view.model_dump(mode="json"), None)


@router.get("/proposals", response_model=ProposalList, responses=error_responses("invalid_request"))
async def list_proposals(
    services: ServicesDep,
    principal: ReadPrincipal,
    state: Annotated[ProposalState, Query(description="Which proposals to list.")] = ProposalState.PENDING,
    limit: Annotated[int, Query(ge=1, le=1000, description="Most proposals to return.")] = 100,
) -> ProposalList:
    """Proposals in one state, newest first; pending ones unless `state` says otherwise."""
    records = await services.store.read(lambda tx: tx.proposals(state, limit))
    return ProposalList(proposals=[ProposalView.from_record(record) for record in records])


@router.get(
    "/proposals/{proposal_uid}",
    response_model=ProposalView,
    responses=error_responses("invalid_request", "not_found"),
)
async def get_proposal(proposal_uid: str, services: ServicesDep, principal: ReadPrincipal) -> ProposalView:
    """One proposal in any state."""
    return ProposalView.from_record(await services.store.read(lambda tx: tx.proposal(proposal_uid)))


@router.post(
    "/proposals",
    response_model=ProposalView,
    status_code=201,
    responses=error_responses("invalid_request", *IDEMPOTENCY_ERRORS, *_CATALOG_ERRORS),
    openapi_extra=mutation_headers(if_match=False),
)
async def propose(
    request: Request, body: ProposalSubmission, services: ServicesDep, principal: ProposePrincipal
) -> JSONResponse:
    """Propose operations for the queue, with a note saying why. Needs the Propose role.

    Each operation's `parameters` are validated against its `parameters_schema` from `GET /api/v2/catalog`; if
    any do not match, nothing is written. The proposal stays `pending` until an operator approves or rejects it,
    or its proposer withdraws it; it never runs by itself.
    """
    key = require_idempotency_key(request)

    async def action(tx: Transaction) -> StoredResponse:
        operations = _proposed(services.worker.catalog(), body.operations)
        record = await tx.propose(
            principal=principal.id, client_id=principal.client_id, note=body.note, operations=operations
        )
        return _stored(ProposalView.from_record(record), 201)

    return await run_idempotent(request, services, principal, key=key, body=body, revision=None, action=action)


@router.put(
    "/proposals/{proposal_uid}",
    response_model=ProposalView,
    responses=error_responses(
        "invalid_request", *IDEMPOTENCY_ERRORS, *_CATALOG_ERRORS, "not_proposer", *_DECISION_ERRORS
    ),
    openapi_extra=mutation_headers(if_match=False),
)
async def revise_proposal(
    proposal_uid: str,
    request: Request,
    body: ProposalRevision,
    services: ServicesDep,
    principal: ProposePrincipal,
) -> JSONResponse:
    """Replace the note and operations of a pending proposal, as its next version. Needs the Propose role.

    Only the identity that made the proposal may revise it, naming the `version` it is based on. The operations
    are validated as for `POST /api/v2/proposals`.
    """
    key = require_idempotency_key(request)

    async def action(tx: Transaction) -> StoredResponse:
        operations = _proposed(services.worker.catalog(), body.operations)
        record = await tx.revise_proposal(
            principal=principal.id,
            client_id=principal.client_id,
            proposal_uid=proposal_uid,
            version=body.version,
            note=body.note,
            operations=operations,
        )
        return _stored(ProposalView.from_record(record))

    return await run_idempotent(request, services, principal, key=key, body=body, revision=None, action=action)


@router.post(
    "/proposals/{proposal_uid}/withdraw",
    response_model=ProposalView,
    responses=error_responses("invalid_request", *IDEMPOTENCY_ERRORS, "not_proposer", *_DECISION_ERRORS),
    openapi_extra=mutation_headers(if_match=False),
)
async def withdraw_proposal(
    proposal_uid: str,
    request: Request,
    body: ProposalVersion,
    services: ServicesDep,
    principal: ProposePrincipal,
) -> JSONResponse:
    """Withdraw a pending proposal; it will not run. Needs the Propose role.

    Only the identity that made the proposal may withdraw it, naming the `version` it is based on.
    """
    key = require_idempotency_key(request)

    async def action(tx: Transaction) -> StoredResponse:
        record = await tx.withdraw_proposal(
            principal=principal.id, client_id=principal.client_id, proposal_uid=proposal_uid, version=body.version
        )
        return _stored(ProposalView.from_record(record))

    return await run_idempotent(request, services, principal, key=key, body=body, revision=None, action=action)


@router.post(
    "/proposals/{proposal_uid}/reject",
    response_model=ProposalView,
    responses=error_responses("invalid_request", *IDEMPOTENCY_ERRORS, "control_required", *_DECISION_ERRORS),
    openapi_extra=mutation_headers(if_match=False),
)
async def reject_proposal(
    proposal_uid: str,
    request: Request,
    body: ProposalRejection,
    services: ServicesDep,
    principal: OperatePrincipal,
) -> JSONResponse:
    """Refuse a pending proposal, with a note saying why. Needs the Operate role and control.

    The decision names the `version` reviewed. The note is recorded in the proposal and the `proposal.rejected`
    event.
    """
    key = require_idempotency_key(request)

    async def action(tx: Transaction) -> StoredResponse:
        record = await tx.reject_proposal(
            principal=principal.id,
            client_id=principal.client_id,
            proposal_uid=proposal_uid,
            version=body.version,
            note=body.note,
        )
        return _stored(ProposalView.from_record(record))

    return await run_idempotent(request, services, principal, key=key, body=body, revision=None, action=action)


@router.post(
    "/proposals/{proposal_uid}/approve",
    response_model=ProposalView,
    responses=queue_edit_responses(200, "invalid_request", *_DECISION_ERRORS, *_CATALOG_ERRORS),
    openapi_extra=mutation_headers(if_match=True),
)
async def approve_proposal(
    proposal_uid: str,
    request: Request,
    body: ProposalVersion,
    services: ServicesDep,
    principal: OperatePrincipal,
) -> JSONResponse:
    """Append a pending proposal's operations to the end of the queue, in order. Needs the Operate role and
    control.

    The decision names the `version` reviewed and takes `If-Match`, as a queue edit does. The operations are
    validated again against the current catalog; if any no longer match, nothing is written. They are recorded
    as submitted by the caller, with `proposal_uid` naming the proposal, and those approved while a queue
    execution is running run in it.
    """
    key = require_idempotency_key(request)
    revision = expected_revision(request)

    async def action(tx: Transaction) -> StoredResponse:
        record, new_revision = await tx.approve_proposal(
            principal=principal.id,
            client_id=principal.client_id,
            expected_revision=revision,
            proposal_uid=proposal_uid,
            version=body.version,
            validate=lambda operations: _descriptor_shas(services.worker.catalog(), operations),
        )
        view = ProposalView.from_record(record)
        return StoredResponse(200, view.model_dump(mode="json"), queue_etag(new_revision))

    return await run_idempotent(request, services, principal, key=key, body=body, revision=revision, action=action)
