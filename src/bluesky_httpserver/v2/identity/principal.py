"""Authenticated callers and the roles that bound what they may do."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Protocol


class Role(IntEnum):
    """Right to use the controller; each role includes every role before it.

    Attributes
    ----------
    READ
        Read the queue, proposals, operations, executions, attempts and events.
    PROPOSE
        Make, revise and withdraw its own proposals.
    OPERATE
        Claim, release and take control; with control, approve and reject proposals, edit the queue, start a queue
        execution, resume a paused operation, close and reopen the worker environment and acknowledge recovery;
        pause, stop and destroy the worker at any time without control.
    ADMIN
        Suspend an identity or a client application, and lift the suspension.
    """

    READ = 1
    PROPOSE = 2
    OPERATE = 3
    ADMIN = 4

    @property
    def claim_value(self) -> str:
        """Value that grants this role in the access token's rights claim."""
        return f"QueueServer.{self.name.capitalize()}"

    @property
    def scope_value(self) -> str:
        """Delegated scope that lets a token acting for a person use up to this role."""
        return f"Queue.{self.name.capitalize()}"


@dataclass(frozen=True)
class Principal:
    """An authenticated caller.

    Attributes
    ----------
    id : str
        Stable identifier of the caller; recorded as holder of control, submitter and event actor; control is the
        caller's, whichever client it acts through.
    client_id : str
        Client application the caller acts through: its own client, or an agent acting on its behalf. Recorded
        with every change the caller makes; it grants nothing, but caps the role.
    role : Role or None
        Role the request may use: the lowest of the identity's role, the token's delegated scope and the
        client's cap; None if it may use none.
    expires_at : int
        When the credential stops being valid, in Unix seconds; long-lived responses such as the event
        stream end then.
    """

    id: str
    client_id: str
    role: Role | None
    expires_at: int


class AuthenticationFailed(Exception):
    """The request carries no valid credential. ``reason`` names the failed check and never contains token
    content."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class IdentityProviderUnavailable(Exception):
    """The token could not be checked because the identity provider's signing keys could not be fetched."""

    def __init__(self) -> None:
        super().__init__("identity provider signing keys are unavailable")


class ClientNotAllowed(Exception):
    """The token was issued to a client application the controller does not accept."""

    def __init__(self, client_id: str):
        self.client_id = client_id
        super().__init__(f"client application {client_id} is not accepted")


class Suspended(Exception):
    """The caller's identity or the client application it acts through is suspended."""

    def __init__(self, kind: str, subject: str):
        self.kind = kind
        self.subject = subject
        super().__init__(f"{kind} {subject} is suspended")


class InsufficientRole(Exception):
    """The caller is authenticated but does not hold the role an action requires."""

    def __init__(self, required: Role, held: Role | None):
        self.required = required
        self.held = held
        super().__init__(f"requires the {required.claim_value} role")


class Authenticator(Protocol):
    async def authenticate(self, token: str) -> Principal:
        """Verify a bearer token and return the caller it identifies.

        Raises
        ------
        AuthenticationFailed
            The token is not a valid credential.
        IdentityProviderUnavailable
            The token could not be checked because signing keys are unavailable.
        """
        ...


def bearer_token(authorization: str | None) -> str:
    """Return the token of an ``Authorization: Bearer`` header value.

    Raises
    ------
    AuthenticationFailed
        The header is absent or not a bearer credential.
    """
    if not authorization:
        raise AuthenticationFailed("missing bearer token")
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise AuthenticationFailed("malformed authorization header")
    return parts[1]


def authorize(principal: Principal, required: Role) -> None:
    """Allow the action only if ``principal`` holds ``required`` or a higher role.

    Raises
    ------
    InsufficientRole
        The principal holds a lower role or none.
    """
    if principal.role is None or principal.role < required:
        raise InsufficientRole(required, principal.role)
