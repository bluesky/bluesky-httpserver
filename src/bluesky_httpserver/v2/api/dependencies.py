"""FastAPI dependencies of the v2 HTTP API: shared services, authentication and role checks."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request
from fastapi.openapi.models import HTTPBearer as HTTPBearerModel
from fastapi.security.base import SecurityBase

from ..gateway import WorkerGateway
from ..identity import Authenticator, Principal, Role, Suspended, authorize, bearer_token
from ..store import Store


@dataclass(frozen=True)
class Services:
    """What the routes of one app use.

    Attributes
    ----------
    store : Store
        The controller queue.
    authenticator : Authenticator
        Verifies bearer tokens.
    worker : WorkerGateway
        The RE Worker, through RE Manager.
    clock : callable, optional
        Unix seconds; ends event streams at token expiry.
    sse_heartbeat_seconds : float, optional
        Longest silence on an event stream before a heartbeat comment is sent.

    Raises
    ------
    ValueError
        ``sse_heartbeat_seconds`` is not positive.
    """

    store: Store
    authenticator: Authenticator
    worker: WorkerGateway
    clock: Callable[[], float] = time.time
    sse_heartbeat_seconds: float = 15.0

    def __post_init__(self) -> None:
        # The heartbeat bounds each wait of an event stream; zero would spin.
        if self.sse_heartbeat_seconds <= 0:
            raise ValueError("sse_heartbeat_seconds must be positive")


def get_services(request: Request) -> Services:
    return request.app.state.services


ServicesDep = Annotated[Services, Depends(get_services)]


class _BearerAuthorization(SecurityBase):
    """Declares bearer authentication in the OpenAPI document and yields the raw ``Authorization`` header.

    FastAPI's ``HTTPBearer`` would judge the header itself, and could not tell a missing header from a malformed
    one; `bearer_token` does that instead.
    """

    def __init__(self) -> None:
        self.model = HTTPBearerModel(
            bearerFormat="JWT",
            description=(
                "Access token from the facility identity provider. Its roles claim must grant"
                " `QueueServer.Read`, `QueueServer.Propose`, `QueueServer.Operate` or `QueueServer.Admin`."
            ),
        )
        self.scheme_name = "bearer"

    async def __call__(self, request: Request) -> str | None:
        return request.headers.get("Authorization")


_bearer_authorization = _BearerAuthorization()


async def authenticated_principal(
    services: ServicesDep, authorization: Annotated[str | None, Depends(_bearer_authorization)]
) -> Principal:
    """The caller identified by the request's bearer token; every route but ``/health`` and ``/ready`` needs it.

    Raises `Suspended` if the caller's identity or client application is suspended.
    """
    principal = await services.authenticator.authenticate(bearer_token(authorization))
    suspension = await services.store.read(lambda tx: tx.suspension_of(principal.id, principal.client_id))
    if suspension is not None:
        raise Suspended(suspension.kind.value, suspension.subject)
    return principal


AuthenticatedPrincipal = Annotated[Principal, Depends(authenticated_principal)]
"""The authenticated caller, whatever role it may use."""


def require_role(role: Role) -> Callable[..., Awaitable[Principal]]:
    """Return a dependency yielding the authenticated caller if it holds ``role`` or a higher one."""

    async def dependency(principal: AuthenticatedPrincipal) -> Principal:
        authorize(principal, role)
        return principal

    return dependency


ReadPrincipal = Annotated[Principal, Depends(require_role(Role.READ))]
ProposePrincipal = Annotated[Principal, Depends(require_role(Role.PROPOSE))]
OperatePrincipal = Annotated[Principal, Depends(require_role(Role.OPERATE))]
AdminPrincipal = Annotated[Principal, Depends(require_role(Role.ADMIN))]
