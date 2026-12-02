from __future__ import annotations

from pathlib import Path

from .records import (
    AttemptState,
    EndAction,
    OperationState,
    ProposalState,
    QueueExecutionState,
    SuspensionKind,
)


class StoreError(Exception):
    """Base class for every error raised by the v2 durable store."""


class StoreLocked(StoreError):
    def __init__(self, path: Path, lock_path: Path):
        self.path = path
        self.lock_path = lock_path
        super().__init__(f"store {path} is already open (lock {lock_path} is held)")


class StoreNotFound(StoreError):
    def __init__(self, path: Path):
        self.path = path
        super().__init__(f"no store at {path}")


class NotAStore(StoreError):
    def __init__(self, path: Path, application_id: int):
        self.path = path
        self.application_id = application_id
        super().__init__(f"{path} is not a bluesky-httpserver v2 store (application_id {application_id:#x})")


class SchemaMismatch(StoreError):
    pass


class MigrationRequired(StoreError):
    def __init__(self, current: int, target: int):
        self.current = current
        self.target = target
        super().__init__(
            f"store schema is at version {current}, version {target} is required; open with allow_migrate=True"
        )


class StaleRevision(StoreError):
    def __init__(self, expected: int, current: int):
        self.expected = expected
        self.current = current
        super().__init__(f"queue revision {expected} is stale; current revision is {current}")


class OperationNotFound(StoreError):
    def __init__(self, operation_uid: str):
        self.operation_uid = operation_uid
        super().__init__(f"operation {operation_uid} does not exist")


class OperationNotPending(StoreError):
    def __init__(self, operation_uid: str, state: OperationState):
        self.operation_uid = operation_uid
        self.state = state
        super().__init__(f"operation {operation_uid} is {state.value}, not queued")


class InvalidReorder(StoreError):
    def __init__(self) -> None:
        super().__init__("reorder must name every queued operation exactly once")


class InvalidPosition(StoreError):
    def __init__(self, position: int, queue_length: int):
        self.position = position
        self.queue_length = queue_length
        super().__init__(f"position {position} is beyond the end of the queue of {queue_length} operations")


class IdempotencyConflict(StoreError):
    def __init__(self) -> None:
        super().__init__("idempotency key was already used for a different request")


class ControlHeld(StoreError):
    def __init__(self, holder: str, acquired_at: int):
        self.holder = holder
        self.acquired_at = acquired_at
        super().__init__(f"control is held by {holder}")


class ControlRequired(StoreError):
    def __init__(self, principal: str, control_uid: str | None = None):
        self.principal = principal
        self.control_uid = control_uid
        if control_uid is None:
            super().__init__(f"{principal} does not hold control")
        else:
            super().__init__(f"{principal} does not hold control grant {control_uid}")


class QueueEmpty(StoreError):
    def __init__(self) -> None:
        super().__init__("cannot start a queue execution on an empty queue")


class ExecutionActive(StoreError):
    def __init__(self, queue_execution_uid: str):
        self.queue_execution_uid = queue_execution_uid
        super().__init__(f"queue execution {queue_execution_uid} is already active")


class ExecutionNotFound(StoreError):
    def __init__(self, queue_execution_uid: str):
        self.queue_execution_uid = queue_execution_uid
        super().__init__(f"queue execution {queue_execution_uid} does not exist")


class ExecutionNotRunning(StoreError):
    def __init__(self, queue_execution_uid: str, state: QueueExecutionState):
        self.queue_execution_uid = queue_execution_uid
        self.state = state
        super().__init__(f"queue execution {queue_execution_uid} is {state.value}, not running")


class ExecutionNotStopping(StoreError):
    def __init__(self, queue_execution_uid: str, state: QueueExecutionState):
        self.queue_execution_uid = queue_execution_uid
        self.state = state
        super().__init__(f"queue execution {queue_execution_uid} is {state.value}, not stopping")


class AttemptNotFound(StoreError):
    def __init__(self, attempt_uid: str):
        self.attempt_uid = attempt_uid
        super().__init__(f"attempt {attempt_uid} does not exist")


class InvalidAttemptTransition(StoreError):
    def __init__(self, attempt_uid: str, current: AttemptState, target: AttemptState):
        self.attempt_uid = attempt_uid
        self.current = current
        self.target = target
        super().__init__(f"attempt {attempt_uid} cannot go from {current.value} to {target.value}")


class AttemptNotLive(StoreError):
    def __init__(self, attempt_uid: str, state: AttemptState):
        self.attempt_uid = attempt_uid
        self.state = state
        super().__init__(f"attempt {attempt_uid} is {state.value}, not claimed or running")


class AttemptNotPaused(StoreError):
    def __init__(self, attempt_uid: str):
        self.attempt_uid = attempt_uid
        super().__init__(f"attempt {attempt_uid} is not paused")


class AttemptEnding(StoreError):
    def __init__(self, attempt_uid: str, action: EndAction):
        self.attempt_uid = attempt_uid
        self.action = action
        super().__init__(f"attempt {attempt_uid} is already being ended by {action.value}")


class DispatchBlocked(StoreError):
    def __init__(self, queue_execution_uid: str):
        self.queue_execution_uid = queue_execution_uid
        super().__init__(f"queue execution {queue_execution_uid} is blocked until recovery is acknowledged")


class NotBlocked(StoreError):
    def __init__(self) -> None:
        super().__init__("no queue execution is blocked")


class WorkerHeldClosed(StoreError):
    def __init__(self) -> None:
        super().__init__("the worker environment is held closed")


class ProposalNotFound(StoreError):
    def __init__(self, proposal_uid: str):
        self.proposal_uid = proposal_uid
        super().__init__(f"proposal {proposal_uid} does not exist")


class NotProposer(StoreError):
    def __init__(self, principal: str, proposal_uid: str):
        self.principal = principal
        self.proposal_uid = proposal_uid
        super().__init__(f"{principal} did not make proposal {proposal_uid}")


class ProposalNotPending(StoreError):
    def __init__(self, proposal_uid: str, state: ProposalState):
        self.proposal_uid = proposal_uid
        self.state = state
        super().__init__(f"proposal {proposal_uid} is {state.value}, not pending")


class StaleProposal(StoreError):
    def __init__(self, proposal_uid: str, expected: int, current: int):
        self.proposal_uid = proposal_uid
        self.expected = expected
        self.current = current
        super().__init__(f"proposal {proposal_uid} is at version {current}, not {expected}")


class AlreadySuspended(StoreError):
    def __init__(self, kind: SuspensionKind, subject: str):
        self.kind = kind
        self.subject = subject
        super().__init__(f"{kind.value} {subject} is already suspended")


class SuspensionNotFound(StoreError):
    def __init__(self, kind: SuspensionKind, subject: str):
        self.kind = kind
        self.subject = subject
        super().__init__(f"{kind.value} {subject} is not suspended")


class SelfSuspension(StoreError):
    def __init__(self) -> None:
        super().__init__("an administrator cannot suspend their own identity or client")
