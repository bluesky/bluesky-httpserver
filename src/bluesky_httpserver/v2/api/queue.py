"""Routes of the catalog, the queue, its operations, queue executions, attempts and recovery.

Every queue mutation takes ``Idempotency-Key`` and ``If-Match``, except the requests on an attempt (pause, resume,
stop, abort, halt, safe stop and stop now), which take only ``Idempotency-Key``; its response carries the new
revision as ``ETag``. Requests on an attempt need the Operate role, and only a resume needs control. Parameters
are validated against the catalog inside the mutation's transaction, after any replay, so a retried request gets
its original response even if the catalog has changed since. Likewise, recovery's fence check runs after any
replay.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, TypeVar

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..identity import Principal
from ..store import (
    AttemptRecord,
    EndAction,
    OperationState,
    PauseOption,
    QueueExecutionRecord,
    ReadTransaction,
    Store,
    StoredResponse,
    Transaction,
)
from .dependencies import OperatePrincipal, ReadPrincipal, Services, ServicesDep
from .errors import error_responses, queue_etag
from .models import (
    ActiveExecutionView,
    AttemptPause,
    AttemptView,
    CatalogView,
    OperationBatch,
    OperationCancellation,
    OperationInsertion,
    OperationList,
    OperationSubmission,
    OperationView,
    QueueExecutionStart,
    QueueExecutionView,
    QueueView,
    RecoveryAcknowledgement,
    ReorderRequest,
)
from .preconditions import (
    IDEMPOTENCY_ERRORS,
    REVISION_ERRORS,
    expected_revision,
    mutation_headers,
    queue_edit_responses,
    require_idempotency_key,
    run_idempotent,
    tagged_responses,
)
from .validation import operation_specs

T = TypeVar("T")

router = APIRouter()

# Errors of a submission, besides those of every queue edit.
_SUBMISSION_ERRORS = (
    "invalid_request",
    "unknown_operation",
    "invalid_parameters",
    "catalog_unavailable",
    "invalid_position",
)


async def _read_with_revision(store: Store, read: Callable[[ReadTransaction], Awaitable[T]]) -> tuple[T, int]:
    """Run ``read`` and read the queue revision in the same transaction."""

    async def fn(tx: ReadTransaction) -> tuple[T, int]:
        return await read(tx), await tx.revision()

    return await store.read(fn)


def _tagged(view: BaseModel, revision: int) -> JSONResponse:
    return JSONResponse(view.model_dump(mode="json"), headers={"ETag": queue_etag(revision)})


def _stored(status_code: int, view: BaseModel, revision: int) -> StoredResponse:
    return StoredResponse(status_code, view.model_dump(mode="json"), queue_etag(revision))


@router.get(
    "/catalog", tags=["catalog"], response_model=CatalogView, responses=error_responses("catalog_unavailable")
)
async def get_catalog(services: ServicesDep, principal: ReadPrincipal) -> CatalogView:
    """The operations that may be submitted now, each with the JSON Schema of its parameters.

    The catalog can change while the server runs; `catalog_sha256` identifies the current one.
    """
    return CatalogView.from_catalog(services.worker.catalog())


@router.get("/queue", tags=["queue"], response_model=QueueView, responses=tagged_responses(200))
async def get_queue(services: ServicesDep, principal: ReadPrincipal) -> JSONResponse:
    """The queued operations in the order they will run.

    `ETag` is the revision to send as `If-Match` on the next edit.
    """
    snapshot = await services.store.read(lambda tx: tx.queue())
    return _tagged(QueueView.from_snapshot(snapshot), snapshot.revision)


@router.post(
    "/queue/reorder",
    tags=["queue"],
    response_model=QueueView,
    responses=queue_edit_responses(200, "invalid_request", "invalid_reorder"),
    openapi_extra=mutation_headers(if_match=True),
)
async def reorder_queue(
    request: Request, body: ReorderRequest, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Put the queued operations in a new order. Needs the Operate role and control."""
    key = require_idempotency_key(request)
    revision = expected_revision(request)

    async def action(tx: Transaction) -> StoredResponse:
        snapshot = await tx.reorder(
            principal=principal.id,
            client_id=principal.client_id,
            expected_revision=revision,
            operation_uids=body.operation_uids,
        )
        return _stored(200, QueueView.from_snapshot(snapshot), snapshot.revision)

    return await run_idempotent(request, services, principal, key=key, body=body, revision=revision, action=action)


@router.post(
    "/queue/clear",
    tags=["queue"],
    response_model=QueueView,
    responses=queue_edit_responses(200),
    openapi_extra=mutation_headers(if_match=True),
)
async def clear_queue(request: Request, services: ServicesDep, principal: OperatePrincipal) -> JSONResponse:
    """Cancel every queued operation in one edit. Needs the Operate role and control.

    Each becomes `cancelled`. With nothing queued, nothing changes and the current revision is returned.
    """
    key = require_idempotency_key(request)
    revision = expected_revision(request)

    async def action(tx: Transaction) -> StoredResponse:
        snapshot = await tx.clear_queue(
            principal=principal.id, client_id=principal.client_id, expected_revision=revision
        )
        return _stored(200, QueueView.from_snapshot(snapshot), snapshot.revision)

    return await run_idempotent(request, services, principal, key=key, body=None, revision=revision, action=action)


@router.get(
    "/operations",
    tags=["queue"],
    response_model=OperationList,
    responses=error_responses("invalid_request", "not_found"),
)
async def list_operations(
    services: ServicesDep,
    principal: ReadPrincipal,
    state: Annotated[
        list[OperationState] | None, Query(description="Only operations in these states; repeat for several.")
    ] = None,
    submitted_by: Annotated[
        str | None, Query(description="Only operations put in the queue by this principal.")
    ] = None,
    before: Annotated[
        str | None,
        Query(
            description="Only operations added before this `operation_uid`; pass the last one received to page"
            " back."
        ),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=1000, description="Most operations to return.")] = 100,
) -> OperationList:
    """Operations in any state, newest first; a finished one's `attempt_uid` names the attempt with its outcome,
    `diagnostic` and `traceback`."""
    records = await services.store.read(
        lambda tx: tx.operations(states=state or (), submitted_by=submitted_by, before=before, limit=limit)
    )
    return OperationList(operations=[OperationView.from_record(record) for record in records])


@router.get(
    "/operations/{operation_uid}",
    tags=["queue"],
    response_model=OperationView,
    responses=tagged_responses(200, "invalid_request", "not_found"),
)
async def get_operation(operation_uid: str, services: ServicesDep, principal: ReadPrincipal) -> JSONResponse:
    """One operation in any state, including cancelled, replaced and finished ones."""
    record, revision = await _read_with_revision(services.store, lambda tx: tx.operation(operation_uid))
    return _tagged(OperationView.from_record(record), revision)


@router.post(
    "/operations",
    tags=["queue"],
    response_model=OperationView,
    status_code=201,
    responses=queue_edit_responses(201, *_SUBMISSION_ERRORS),
    openapi_extra=mutation_headers(if_match=True),
)
async def submit_operation(
    request: Request, body: OperationInsertion, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Add an operation to the queue, at its end or at `position`. Needs the Operate role and control.

    `parameters` are validated against the operation's `parameters_schema` from `GET /api/v2/catalog`; if they
    do not match, nothing is written. An operation submitted while a queue execution is running runs in it.
    """
    key = require_idempotency_key(request)
    revision = expected_revision(request)

    async def action(tx: Transaction) -> StoredResponse:
        descriptor = services.worker.catalog().validate(body.operation_id, body.operation_version, body.parameters)
        record, new_revision = await tx.submit(
            principal=principal.id,
            client_id=principal.client_id,
            expected_revision=revision,
            operation_id=body.operation_id,
            operation_version=body.operation_version,
            parameters=body.parameters,
            descriptor_sha256=descriptor.sha256,
            position=body.position,
        )
        return _stored(201, OperationView.from_record(record), new_revision)

    return await run_idempotent(request, services, principal, key=key, body=body, revision=revision, action=action)


@router.post(
    "/operations/batch",
    tags=["queue"],
    response_model=OperationList,
    status_code=201,
    responses=queue_edit_responses(201, *_SUBMISSION_ERRORS),
    openapi_extra=mutation_headers(if_match=True),
)
async def submit_operations(
    request: Request, body: OperationBatch, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Add several operations to the queue in one edit, in order, at its end or from `position` on. Needs the
    Operate role and control.

    Every operation is validated as for `POST /api/v2/operations`; if any does not match, nothing is written and
    `details.errors` gives each problem's path, e.g. `$.operations[1].parameters.num`.
    """
    key = require_idempotency_key(request)
    revision = expected_revision(request)

    async def action(tx: Transaction) -> StoredResponse:
        operations = operation_specs(services.worker.catalog(), body.operations)
        records, new_revision = await tx.submit_many(
            principal=principal.id,
            client_id=principal.client_id,
            expected_revision=revision,
            operations=operations,
            position=body.position,
        )
        view = OperationList(operations=[OperationView.from_record(record) for record in records])
        return _stored(201, view, new_revision)

    return await run_idempotent(request, services, principal, key=key, body=body, revision=revision, action=action)


@router.post(
    "/operations/cancel",
    tags=["queue"],
    response_model=OperationList,
    responses=queue_edit_responses(200, "invalid_request", "not_found", "operation_not_queued"),
    openapi_extra=mutation_headers(if_match=True),
)
async def cancel_operations(
    request: Request, body: OperationCancellation, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Cancel several queued operations in one edit; each becomes `cancelled`. Needs the Operate role and
    control.

    If any is not queued, none is cancelled.
    """
    key = require_idempotency_key(request)
    revision = expected_revision(request)

    async def action(tx: Transaction) -> StoredResponse:
        records, new_revision = await tx.cancel_many(
            principal=principal.id,
            client_id=principal.client_id,
            expected_revision=revision,
            operation_uids=body.operation_uids,
        )
        view = OperationList(operations=[OperationView.from_record(record) for record in records])
        return _stored(200, view, new_revision)

    return await run_idempotent(request, services, principal, key=key, body=body, revision=revision, action=action)


@router.put(
    "/operations/{operation_uid}",
    tags=["queue"],
    response_model=OperationView,
    responses=queue_edit_responses(
        200,
        "invalid_request",
        "unknown_operation",
        "invalid_parameters",
        "not_found",
        "operation_not_queued",
        "catalog_unavailable",
    ),
    openapi_extra=mutation_headers(if_match=True),
)
async def replace_operation(
    operation_uid: str,
    request: Request,
    body: OperationSubmission,
    services: ServicesDep,
    principal: OperatePrincipal,
) -> JSONResponse:
    """Replace a queued operation by a new one at the same position. Needs the Operate role and control.

    Returns the new operation. The old one becomes `replaced`, and its `replaced_by` names the new one.
    """
    key = require_idempotency_key(request)
    revision = expected_revision(request)

    async def action(tx: Transaction) -> StoredResponse:
        descriptor = services.worker.catalog().validate(body.operation_id, body.operation_version, body.parameters)
        record, new_revision = await tx.replace(
            principal=principal.id,
            client_id=principal.client_id,
            expected_revision=revision,
            operation_uid=operation_uid,
            operation_id=body.operation_id,
            operation_version=body.operation_version,
            parameters=body.parameters,
            descriptor_sha256=descriptor.sha256,
        )
        return _stored(200, OperationView.from_record(record), new_revision)

    return await run_idempotent(request, services, principal, key=key, body=body, revision=revision, action=action)


@router.delete(
    "/operations/{operation_uid}",
    tags=["queue"],
    response_model=OperationView,
    responses=queue_edit_responses(200, "invalid_request", "not_found", "operation_not_queued"),
    openapi_extra=mutation_headers(if_match=True),
)
async def cancel_operation(
    operation_uid: str, request: Request, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Remove a queued operation from the queue; it becomes `cancelled`. Needs the Operate role and control.

    Only queued operations can be cancelled: once taken to run, an operation can no longer be edited.
    """
    key = require_idempotency_key(request)
    revision = expected_revision(request)

    async def action(tx: Transaction) -> StoredResponse:
        record, new_revision = await tx.cancel(
            principal=principal.id,
            client_id=principal.client_id,
            expected_revision=revision,
            operation_uid=operation_uid,
        )
        return _stored(200, OperationView.from_record(record), new_revision)

    return await run_idempotent(request, services, principal, key=key, body=None, revision=revision, action=action)


@router.get(
    "/active-execution", tags=["executions"], response_model=ActiveExecutionView, responses=tagged_responses(200)
)
async def get_active_execution(services: ServicesDep, principal: ReadPrincipal) -> JSONResponse:
    """What runs now: the running or stopping queue execution and its claimed or running attempt.

    Names what the stop routes take, without replaying events. Either is null when there is none.
    """

    async def read(tx: ReadTransaction) -> tuple[QueueExecutionRecord | None, AttemptRecord | None]:
        return await tx.active_execution(), await tx.live_attempt()

    (execution, attempt), revision = await _read_with_revision(services.store, read)
    view = ActiveExecutionView(
        queue_execution=None if execution is None else QueueExecutionView.from_record(execution),
        live_attempt=(
            None
            if attempt is None
            else AttemptView.from_record(attempt, services.worker.runs(attempt.attempt_uid))
        ),
    )
    return _tagged(view, revision)


@router.get(
    "/attempts/{attempt_uid}",
    tags=["executions"],
    response_model=AttemptView,
    responses=tagged_responses(200, "invalid_request", "not_found"),
)
async def get_attempt(attempt_uid: str, services: ServicesDep, principal: ReadPrincipal) -> JSONResponse:
    """One attempt to execute an operation; event `attempt_uid` fields name attempts."""
    record, revision = await _read_with_revision(services.store, lambda tx: tx.attempt(attempt_uid))
    return _tagged(AttemptView.from_record(record, services.worker.runs(attempt_uid)), revision)


_ATTEMPT_REQUEST_ERRORS = (*IDEMPOTENCY_ERRORS, "invalid_request", "not_found", "attempt_not_live")
"""Errors of every request on an attempt."""


@router.post(
    "/attempts/{attempt_uid}/pause",
    tags=["executions"],
    response_model=AttemptView,
    status_code=202,
    responses=tagged_responses(202, *_ATTEMPT_REQUEST_ERRORS),
    openapi_extra=mutation_headers(if_match=False),
)
async def pause_attempt(
    attempt_uid: str, request: Request, body: AttemptPause, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Pause a live attempt and keep it paused until it is resumed or ended. Needs the Operate role; control is
    not needed.

    The request is recorded at once; the controller then pauses the plan, and `operation.paused` reports that the
    pause has landed. A pause already asked for is escalated to `immediate`, never weakened. While paused,
    `GET /ready` reports `dispatch: paused`. Takes no `If-Match`.
    """
    key = require_idempotency_key(request)

    async def action(tx: Transaction) -> StoredResponse:
        record, revision = await tx.request_pause(
            principal=principal.id, client_id=principal.client_id, attempt_uid=attempt_uid, option=body.option
        )
        return _stored(202, AttemptView.from_record(record), revision)

    return await run_idempotent(request, services, principal, key=key, body=body, revision=None, action=action)


@router.post(
    "/attempts/{attempt_uid}/resume",
    tags=["executions"],
    response_model=AttemptView,
    status_code=202,
    responses=tagged_responses(
        202, *_ATTEMPT_REQUEST_ERRORS, "control_required", "attempt_not_paused", "attempt_ending"
    ),
    openapi_extra=mutation_headers(if_match=False),
)
async def resume_attempt(
    attempt_uid: str, request: Request, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Continue a paused attempt. Needs the Operate role and control.

    Needs the pause to have landed (`operation.paused`); `operation.resumed` reports the plan running again.
    Takes no `If-Match`.
    """
    key = require_idempotency_key(request)

    async def action(tx: Transaction) -> StoredResponse:
        record, revision = await tx.request_resume(
            principal=principal.id, client_id=principal.client_id, attempt_uid=attempt_uid
        )
        return _stored(202, AttemptView.from_record(record), revision)

    return await run_idempotent(request, services, principal, key=key, body=None, revision=None, action=action)


_END_RESPONSES = tagged_responses(202, *_ATTEMPT_REQUEST_ERRORS, "attempt_not_paused", "attempt_ending")


async def _end_attempt(
    action: EndAction, attempt_uid: str, request: Request, services: Services, principal: Principal
) -> JSONResponse:
    key = require_idempotency_key(request)

    async def end(tx: Transaction) -> StoredResponse:
        record, revision = await tx.request_end(
            principal=principal.id, client_id=principal.client_id, attempt_uid=attempt_uid, action=action
        )
        return _stored(202, AttemptView.from_record(record), revision)

    return await run_idempotent(request, services, principal, key=key, body=None, revision=None, action=end)


@router.post(
    "/attempts/{attempt_uid}/stop",
    tags=["executions"],
    response_model=AttemptView,
    status_code=202,
    responses=_END_RESPONSES,
    openapi_extra=mutation_headers(if_match=False),
)
async def stop_attempt(
    attempt_uid: str, request: Request, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Stop a paused attempt: the controller ends the paused plan as a success after its cleanup. Needs the
    Operate role; control is not needed.

    Needs a paused attempt. The queue execution stops once the attempt ends. Takes no `If-Match`.
    """
    return await _end_attempt(EndAction.STOP, attempt_uid, request, services, principal)


@router.post(
    "/attempts/{attempt_uid}/abort",
    tags=["executions"],
    response_model=AttemptView,
    status_code=202,
    responses=_END_RESPONSES,
    openapi_extra=mutation_headers(if_match=False),
)
async def abort_attempt(
    attempt_uid: str, request: Request, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Abort a paused attempt: the controller ends it as aborted after its cleanup. Needs the Operate role;
    control is not needed.

    Needs a paused attempt. The queue execution stops once the attempt ends. Takes no `If-Match`.
    """
    return await _end_attempt(EndAction.ABORT, attempt_uid, request, services, principal)


@router.post(
    "/attempts/{attempt_uid}/halt",
    tags=["executions"],
    response_model=AttemptView,
    status_code=202,
    responses=_END_RESPONSES,
    openapi_extra=mutation_headers(if_match=False),
)
async def halt_attempt(
    attempt_uid: str, request: Request, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Halt a paused attempt: the controller ends it at once without cleanup. Needs the Operate role; control
    is not needed.

    Needs a paused attempt. The queue execution stops once the attempt ends. Takes no `If-Match`.
    """
    return await _end_attempt(EndAction.HALT, attempt_uid, request, services, principal)


@router.post(
    "/attempts/{attempt_uid}/safe-stop",
    tags=["executions"],
    response_model=AttemptView,
    status_code=202,
    responses=tagged_responses(202, *_ATTEMPT_REQUEST_ERRORS),
    openapi_extra=mutation_headers(if_match=False),
)
async def safe_stop_attempt(
    attempt_uid: str, request: Request, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Stop a live attempt safely, in one request. Needs the Operate role; control is not needed.

    The request is recorded at once; the controller then pauses the plan at its next checkpoint, then aborts it;
    an end already requested stands. A plan in the middle of a move or a wait continues until its next
    checkpoint; `stop-now` interrupts it. If the operation finishes first, its own outcome stands. Either way, the
    queue execution stops once the attempt ends. Takes no `If-Match`, so a stop never fails because the queue
    changed.
    """
    return await _stop_attempt(PauseOption.DEFERRED, attempt_uid, request, services, principal)


@router.post(
    "/attempts/{attempt_uid}/stop-now",
    tags=["executions"],
    response_model=AttemptView,
    status_code=202,
    responses=tagged_responses(202, *_ATTEMPT_REQUEST_ERRORS),
    openapi_extra=mutation_headers(if_match=False),
)
async def stop_attempt_now(
    attempt_uid: str, request: Request, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Stop a live attempt at once, in one request. Needs the Operate role; control is not needed.

    The request is recorded at once; the controller then pauses the plan immediately, interrupting a move or a
    wait in progress, then aborts it; an end already requested stands. It also escalates a pause that has not
    landed yet. If the operation finishes first, or fails while being stopped, its own outcome stands. Either way,
    the queue execution stops once the attempt ends. Takes no `If-Match`, so a stop never fails because the queue
    changed.
    """
    return await _stop_attempt(PauseOption.IMMEDIATE, attempt_uid, request, services, principal)


async def _stop_attempt(
    option: PauseOption, attempt_uid: str, request: Request, services: Services, principal: Principal
) -> JSONResponse:
    key = require_idempotency_key(request)

    async def stop(tx: Transaction) -> StoredResponse:
        record, revision = await tx.request_stop(
            principal=principal.id, client_id=principal.client_id, attempt_uid=attempt_uid, option=option
        )
        return _stored(202, AttemptView.from_record(record), revision)

    return await run_idempotent(request, services, principal, key=key, body=None, revision=None, action=stop)


@router.get(
    "/queue-executions/{queue_execution_uid}",
    tags=["executions"],
    response_model=QueueExecutionView,
    responses=tagged_responses(200, "invalid_request", "not_found"),
)
async def get_queue_execution(
    queue_execution_uid: str, services: ServicesDep, principal: ReadPrincipal
) -> JSONResponse:
    """One run of the queue."""
    record, revision = await _read_with_revision(
        services.store, lambda tx: tx.queue_execution(queue_execution_uid)
    )
    return _tagged(QueueExecutionView.from_record(record), revision)


@router.post(
    "/queue-executions",
    tags=["executions"],
    response_model=QueueExecutionView,
    status_code=201,
    responses=queue_edit_responses(
        201, "invalid_request", "execution_active", "queue_empty", "dispatch_blocked", "worker_closed"
    ),
    openapi_extra=mutation_headers(if_match=True),
)
async def start_queue_execution(
    request: Request, body: QueueExecutionStart, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Start running the queue, one operation at a time in queue order. Needs the Operate role and control.

    The execution also runs operations submitted after it started, and does not need control once started.
    It ends when no queued operation is left, when it is stopped, or when an operation fails under
    `stop_on_failure`; with `keep_open` it keeps running when the queue empties, and may start on an empty one.
    Send `{}` for the defaults.
    """
    key = require_idempotency_key(request)
    revision = expected_revision(request)

    async def action(tx: Transaction) -> StoredResponse:
        record, new_revision = await tx.start_queue_execution(
            principal=principal.id,
            client_id=principal.client_id,
            expected_revision=revision,
            policy=body.policy,
            keep_open=body.keep_open,
        )
        return _stored(201, QueueExecutionView.from_record(record), new_revision)

    return await run_idempotent(request, services, principal, key=key, body=body, revision=revision, action=action)


@router.post(
    "/queue-executions/{queue_execution_uid}/stop",
    tags=["executions"],
    response_model=QueueExecutionView,
    responses=tagged_responses(
        200, *IDEMPOTENCY_ERRORS, *REVISION_ERRORS, "invalid_request", "not_found", "execution_not_running"
    ),
    openapi_extra=mutation_headers(if_match=True),
)
async def stop_queue_execution(
    queue_execution_uid: str, request: Request, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Stop a running queue execution once its current operation finishes. Needs the Operate role; control is
    not needed.

    The execution becomes `stopping`, or `stopped` at once if no operation is claimed or running. Operations
    not yet taken to run stay queued.
    """
    key = require_idempotency_key(request)
    revision = expected_revision(request)

    async def action(tx: Transaction) -> StoredResponse:
        record, new_revision = await tx.stop_queue_execution(
            principal=principal.id,
            client_id=principal.client_id,
            expected_revision=revision,
            queue_execution_uid=queue_execution_uid,
        )
        return _stored(200, QueueExecutionView.from_record(record), new_revision)

    return await run_idempotent(request, services, principal, key=key, body=None, revision=revision, action=action)


@router.post(
    "/queue-executions/{queue_execution_uid}/stop/cancel",
    tags=["executions"],
    response_model=QueueExecutionView,
    responses=queue_edit_responses(200, "invalid_request", "not_found", "execution_not_stopping"),
    openapi_extra=mutation_headers(if_match=True),
)
async def cancel_stop_queue_execution(
    queue_execution_uid: str, request: Request, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Cancel a pending stop of a queue execution; it runs on. Needs the Operate role and control.

    A stop, abort or halt requested on its live attempt still stops it when that attempt ends.
    """
    key = require_idempotency_key(request)
    revision = expected_revision(request)

    async def action(tx: Transaction) -> StoredResponse:
        record, new_revision = await tx.cancel_stop_queue_execution(
            principal=principal.id,
            client_id=principal.client_id,
            expected_revision=revision,
            queue_execution_uid=queue_execution_uid,
        )
        return _stored(200, QueueExecutionView.from_record(record), new_revision)

    return await run_idempotent(request, services, principal, key=key, body=None, revision=revision, action=action)


@router.post(
    "/recovery/acknowledge",
    tags=["executions"],
    response_model=QueueExecutionView,
    responses=queue_edit_responses(200, "invalid_request", "not_blocked", "no_fence_evidence"),
    openapi_extra=mutation_headers(if_match=True),
)
async def acknowledge_recovery(
    request: Request, body: RecoveryAcknowledgement, services: ServicesDep, principal: OperatePrincipal
) -> JSONResponse:
    """Clear the dispatch block left by an attempt whose outcome could not be proven. Needs the Operate role
    and control.

    Succeeds only while RE Manager reports nothing running. The blocked execution becomes `stopped`, queued
    operations stay queued, and the controller reopens the worker environment if it is gone. Start a new queue
    execution to continue.
    """
    key = require_idempotency_key(request)
    revision = expected_revision(request)

    async def action(tx: Transaction) -> StoredResponse:
        record, new_revision = await tx.acknowledge_recovery(
            principal=principal.id,
            client_id=principal.client_id,
            expected_revision=revision,
            note=body.note,
            fence=services.worker.fence_evidence,
        )
        return _stored(200, QueueExecutionView.from_record(record), new_revision)

    return await run_idempotent(request, services, principal, key=key, body=body, revision=revision, action=action)
