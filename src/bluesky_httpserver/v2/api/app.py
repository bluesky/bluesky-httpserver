"""Assembly of the v2 FastAPI application."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from ..._version import __version__
from . import access, control, events, proposals, queue, worker
from .dependencies import ReadPrincipal, ServicesDep
from .errors import install_error_handlers
from .middleware import RequestIdMiddleware
from .models import HealthView, ReadinessView

# The OpenAPI document's description: how a client, human or agent, is meant to use the API.
_GUIDE = """\
Queue and run operations on a Bluesky instrument. People operate it; agents propose work for them to approve.

## Authentication

Every route except `GET /health` and `GET /ready` needs `Authorization: Bearer <token>`, an access token from
the facility identity provider. Each role includes those above it.

| Role | Claim value | Allows |
|---|---|---|
| Read | `QueueServer.Read` | every `GET` |
| Propose | `QueueServer.Propose` | making, revising and withdrawing its own proposals |
| Operate | `QueueServer.Operate` | taking control; with control, approving and rejecting proposals, editing and \
starting the queue, resuming a paused operation, closing and reopening the worker environment, and acknowledging \
recovery; pausing, stopping and destroying the worker at any time |
| Admin | `QueueServer.Admin` | suspending an identity or a client application |

A request may use the lowest of: the role its identity holds; for a token acting for a person, the delegated
scope it was issued for (`Queue.Read`, `Queue.Propose`, `Queue.Operate` or `Queue.Admin`); and the cap of the
client application it was issued to. A token from a client application this controller does not accept is
refused with 403 `client_not_allowed`, and one from a suspended identity or client with 403 `suspended`. Every
change is recorded as the principal's, together with its client: `proposed_via` on proposals, `submitted_via` on
operations, `started_via` on queue executions and `client_id` on events. `GET /api/v2/whoami` returns the caller's
principal, client application and the role its requests may use.

## Proposing work

Nothing runs unless an operator approved it.

1. `GET /api/v2/catalog` lists the operations, with the JSON Schema of each one's `parameters`.
2. `POST /api/v2/proposals` proposes an ordered batch of operations with a note saying why. Each operation is
   validated against the catalog; the proposal stays `pending` and never runs by itself.
3. `PUT /api/v2/proposals/{proposal_uid}` revises a pending proposal and `POST .../withdraw` withdraws it; only
   the identity that made it may, naming the `version` it is based on.
4. The events `proposal.approved`, with the queued operations' uids, and `proposal.rejected`, with the operator's
   note, report the decision.

## Operating

1. `POST /api/v2/control/claim` takes control when nobody holds it. One person holds control at a time and it
   does not expire: `POST /api/v2/control/release` gives it up, and `POST /api/v2/control/take` takes it from its
   holder with a note. A change of holder leaves approved and running work as it is.
2. `GET /api/v2/proposals` lists pending proposals. `POST .../approve` appends a proposal's operations to the end
   of the queue in order; it names the `version` reviewed and takes `If-Match`. `POST .../reject` refuses it
   with a note.
3. `GET /api/v2/queue` returns the queue, and its revision as the `ETag` header, e.g. `"qrev-7"`. With control,
   `POST /api/v2/operations` adds an operation directly, and `PUT` and `DELETE /api/v2/operations/{uid}` and
   `POST /api/v2/queue/reorder` edit the queue; each takes `If-Match` and returns the new revision as `ETag`.
   `POST /api/v2/operations/batch` adds several operations in one edit, and `position` (0 for the front) on it or
   on `POST /api/v2/operations` inserts them instead of appending. `POST /api/v2/operations/cancel` cancels
   several, and `POST /api/v2/queue/clear` cancels every queued operation.
4. `POST /api/v2/queue-executions` runs the queue in order; operations added while it runs, by approval or
   directly, run in their turn. With `keep_open: true` it keeps running when the queue empties, until stopped.
5. `GET /api/v2/events`, or the server-sent event stream `GET /api/v2/events/stream`, reports progress.
6. `GET /api/v2/operations` lists operations newest first, filtered by `state` and `submitted_by`; pass the last
   `operation_uid` received as `before` for older ones. A finished operation's `attempt_uid` names the attempt
   with its `diagnostic` and, for a failure, its `traceback`.

## Retries and conflicts

- **Idempotency-Key.** Every mutation needs one, new for each intended change. After a timeout, a network
  error or a 5xx response, resend the same request with the same key: if it was performed, the original
  response is returned and nothing is repeated. Reusing a key on the same route for a different request is
  refused with 409 `idempotency_conflict`.
- **If-Match.** Every queue edit, including approving a proposal, names the revision it is based on. If the
  queue has changed since, because another client edited it or an operation was taken to run, the edit is
  refused with 412 `stale_revision` and nothing is written; the response's `ETag` is the current revision.
  Re-read the queue, decide again, and send the new edit with a new key.
- **Proposal versions.** Revising, withdrawing, approving and rejecting a proposal name the `version` they are
  based on. If it has changed since, the request is refused with 409 `stale_proposal` and nothing is written;
  re-read the proposal and decide again.

## Stopping and recovery

Stopping needs the Operate role but not control, so an operator can stop work that another principal
started. `GET /api/v2/active-execution` names the running queue execution and its live attempt.

- `POST /api/v2/attempts/{attempt_uid}/safe-stop` pauses the running operation at its next checkpoint and
  aborts it. A move or a wait in progress runs to its end first.
- `POST /api/v2/attempts/{attempt_uid}/stop-now` pauses the running operation at once, interrupting a move or
  a wait, and aborts it; it also escalates a pause that has not landed.
- After either, the queue execution stops once the operation ends, whatever its outcome. Neither can be
  undone.
- `POST /api/v2/attempts/{attempt_uid}/pause` pauses the running operation, at its next checkpoint (`deferred`)
  or at once (`immediate`), and leaves it paused; `GET /ready` then reports `dispatch: paused`. `POST
  .../resume` (Operate role, with control) continues it. `POST .../stop` ends it as a success, `POST .../abort`
  as aborted, and `POST .../halt` without letting the plan clean up; each needs the pause to have landed
  (`operation.paused`) and stops the queue execution once the operation ends.
- `POST /api/v2/queue-executions/{queue_execution_uid}/stop` lets the current operation finish and then stops
  the queue execution; it takes `If-Match`. `POST /api/v2/queue-executions/{queue_execution_uid}/stop/cancel`
  (Operate role, with control) cancels a pending stop.
- If the controller cannot prove how an operation ended, for example because RE Manager stopped answering,
  the operation becomes `unknown` and nothing more runs: starting a queue execution is refused with 409
  `dispatch_blocked`. Once RE Manager reports nothing running, `POST /api/v2/recovery/acknowledge` (Operate
  role, with control) clears the block; queued operations stay queued.
- `POST /api/v2/worker/destroy` with a note kills the worker as a last resort: the running operation becomes
  `unknown` and dispatch blocks until recovery is acknowledged. `POST /api/v2/worker/close` (Operate role, with
  control, while nothing runs) holds the worker environment closed, and `POST /api/v2/worker/open` lets the
  controller reopen it.
- `GET /ready` says whether work can run now, and if not, why.

## Access

`GET /api/v2/suspensions` lists suspended identities and client applications. An Admin suspends one with
`POST /api/v2/suspensions` and a note, and lifts the suspension with `POST /api/v2/suspensions/lift`. A
suspended caller's requests are refused at once and its event streams end.

## Responses

- Every response carries an `X-Request-ID` header.
- Errors have the body `{"error": {"code", "message", "details", "request_id"}}`. Branch on `code`, which is
  stable; `message` is for people. Each route lists the codes it may return.
- Timestamps are RFC 3339 UTC strings, except inside event `payload`s, where they are integer microseconds
  since the Unix epoch.
"""

_TAGS = [
    {"name": "catalog", "description": "Operations that may be submitted."},
    {
        "name": "proposals",
        "description": "Work proposed for the queue; it runs only once an operator approves it.",
    },
    {"name": "queue", "description": "The queue and its operations; edits need control and `If-Match`."},
    {"name": "executions", "description": "Runs of the queue, and the attempts that execute its operations."},
    {
        "name": "control",
        "description": "Who may change the queue and start it; one holder at a time, until released or taken.",
    },
    {"name": "events", "description": "Everything that happens to the queue, paged or streamed."},
    {
        "name": "access",
        "description": "The caller's identity, and suspensions of identities and client applications.",
    },
    {
        "name": "worker",
        "description": "The worker environment: holding it closed for maintenance, reopening it, and destroying it"
        " as a last resort.",
    },
    {"name": "health", "description": "Liveness and readiness; need no token."},
]


def _operation_id(route: APIRoute) -> str:
    # The handler name, e.g. ``submit_operation``: short and stable for generated clients and agent tools.
    return route.name


def create_app(lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]]) -> FastAPI:
    """Build the v2 HTTP API, which serves only inside ``lifespan``.

    On entry, ``lifespan`` sets ``app.state.services`` to the `Services` the routes use, and keeps them usable
    until it exits: the store open, the authenticator's HTTP client open, and ``worker.run()`` running. The app
    manages none of them and only reads from the worker gateway.

    Parameters
    ----------
    lifespan : callable
        Receives the app and returns the context it serves inside.

    Returns
    -------
    FastAPI
    """
    # The default documentation routes would be unauthenticated; the schema is served below instead.
    app = FastAPI(
        title="bluesky-httpserver v2",
        version=__version__,
        description=_GUIDE,
        openapi_tags=_TAGS,
        generate_unique_id_function=_operation_id,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    install_error_handlers(app)
    app.add_middleware(RequestIdMiddleware)

    @app.get("/health", tags=["health"], response_model=HealthView)
    async def health() -> HealthView:
        """Whether the server is up."""
        return HealthView(status="ok")

    @app.get(
        "/ready",
        tags=["health"],
        response_model=ReadinessView,
        responses={503: {"model": ReadinessView, "description": "Not ready; the fields say why."}},
    )
    async def ready(services: ServicesDep) -> JSONResponse:
        """Whether the controller can run work now; needs no token."""
        view = ReadinessView.from_readiness(services.worker.readiness())
        return JSONResponse(view.model_dump(mode="json"), status_code=200 if view.ready else 503)

    @app.get("/api/v2/openapi.json", include_in_schema=False)
    async def openapi(request: Request, principal: ReadPrincipal) -> JSONResponse:
        return JSONResponse(request.app.openapi())

    app.include_router(queue.router, prefix="/api/v2")
    app.include_router(control.router, prefix="/api/v2")
    app.include_router(proposals.router, prefix="/api/v2")
    app.include_router(events.router, prefix="/api/v2")
    app.include_router(access.router, prefix="/api/v2")
    app.include_router(worker.router, prefix="/api/v2")
    return app
