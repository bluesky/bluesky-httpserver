"""Immutable records returned by the v2 durable store.

Timestamps are integer UTC microseconds since the Unix epoch.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class OperationState(StrEnum):
    """Where an operation is in its lifecycle.

    Attributes
    ----------
    QUEUED
        Waiting in the queue; can still be edited.
    CANCELLED
        Withdrawn from the queue; will not run.
    REPLACED
        Superseded by another operation that took its place; will not run.
    CLAIMED
        Taken off the queue to run; can no longer be edited.
    RUNNING
        Running on the worker.
    SUCCEEDED
        Ran to completion.
    FAILED
        Ran and failed; will not be retried.
    ABORTED
        Stopped before finishing.
    UNKNOWN
        Its outcome could not be proven; later evidence from the manager may still record the real one.
    """

    QUEUED = "queued"
    CANCELLED = "cancelled"
    REPLACED = "replaced"
    CLAIMED = "claimed"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ABORTED = "aborted"
    UNKNOWN = "unknown"


class ActorKind(StrEnum):
    """Who caused an event.

    Attributes
    ----------
    PRINCIPAL
        A client acting through the API.
    SCHEDULER
        The controller's scheduler, acting for a queue execution.
    SYSTEM
        The controller acting on its own behalf, e.g. the worker gateway reporting the worker environment
        destroyed.
    """

    PRINCIPAL = "principal"
    SCHEDULER = "scheduler"
    SYSTEM = "system"


class EventType(StrEnum):
    """Kind of event.

    Attributes
    ----------
    OPERATION_SUBMITTED
        An operation was added to the queue, by submission or as a replacement.
    OPERATION_REPLACED
        A queued operation was replaced by a new one at the same position.
    OPERATION_CANCELLED
        A queued operation was cancelled and removed from the queue.
    QUEUE_REORDERED
        The queue order was changed.
    OPERATION_CLAIMED
        A queued operation was taken off the queue to run.
    OPERATION_RUNNING
        A claimed operation started running on the worker.
    OPERATION_SUCCEEDED
        An operation ran to completion.
    OPERATION_FAILED
        An operation ran and failed.
    OPERATION_ABORTED
        An operation was stopped before finishing.
    OPERATION_UNKNOWN
        An operation's outcome could not be proven; its queue execution is blocked.
    OPERATION_PAUSE_REQUESTED
        A principal asked for a live operation to be paused; ``option`` is ``deferred`` (at its next checkpoint)
        or ``immediate`` (at once).
    OPERATION_RESUME_REQUESTED
        A principal asked for a paused operation to continue.
    OPERATION_END_REQUESTED
        A principal asked for an operation to end once paused; ``action`` is ``stop``, ``abort`` or ``halt``.
    OPERATION_PAUSED
        RE Manager reported a running operation paused.
    OPERATION_RESUMED
        RE Manager reported a paused operation running again.
    QUEUE_EXECUTION_STARTED
        The queue started running.
    QUEUE_EXECUTION_STOP_REQUESTED
        The queue was asked to stop after the current operation.
    QUEUE_EXECUTION_STOP_CANCELLED
        A pending stop of the queue execution was cancelled; it runs on.
    QUEUE_EXECUTION_COMPLETED
        The queue finished; no admitted operation is left to run.
    QUEUE_EXECUTION_STOPPED
        The queue stopped before running all admitted operations.
    QUEUE_EXECUTION_BLOCKED
        The queue stopped dispatching because an operation's outcome could not be proven.
    CONTROL_CLAIMED
        A principal claimed control while nobody held it.
    CONTROL_RELEASED
        The principal holding control gave it up.
    CONTROL_TAKEN
        A principal took control, from its holder if anyone held it, with a note saying why.
    PROPOSAL_SUBMITTED
        A principal proposed operations for the queue.
    PROPOSAL_REVISED
        The proposer replaced a pending proposal's note and operations.
    PROPOSAL_WITHDRAWN
        The proposer withdrew a pending proposal.
    PROPOSAL_REJECTED
        An operator rejected a pending proposal, with a note saying why.
    PROPOSAL_APPROVED
        An operator approved a pending proposal; its operations were added to the end of the queue.
    ACCESS_SUSPENDED
        An administrator suspended an identity or a client application, with a note saying why.
    ACCESS_RESTORED
        An administrator lifted the suspension of an identity or a client application.
    WORKER_FENCED
        A principal acknowledged recovery while RE Manager reported the worker idle; the block was cleared.
    WORKER_CLOSE_REQUESTED
        A principal asked for the worker environment to be held closed.
    WORKER_OPEN_REQUESTED
        A principal let the controller reopen the worker environment.
    WORKER_DESTROY_REQUESTED
        A principal asked for the worker to be killed, with a note saying why.
    WORKER_DESTROYED
        RE Manager reported the worker environment gone after a destroy was asked for.
    """

    OPERATION_SUBMITTED = "operation.submitted"
    OPERATION_REPLACED = "operation.replaced"
    OPERATION_CANCELLED = "operation.cancelled"
    QUEUE_REORDERED = "queue.reordered"
    OPERATION_CLAIMED = "operation.claimed"
    OPERATION_RUNNING = "operation.running"
    OPERATION_SUCCEEDED = "operation.succeeded"
    OPERATION_FAILED = "operation.failed"
    OPERATION_ABORTED = "operation.aborted"
    OPERATION_UNKNOWN = "operation.unknown"
    OPERATION_PAUSE_REQUESTED = "operation.pause_requested"
    OPERATION_RESUME_REQUESTED = "operation.resume_requested"
    OPERATION_END_REQUESTED = "operation.end_requested"
    OPERATION_PAUSED = "operation.paused"
    OPERATION_RESUMED = "operation.resumed"
    QUEUE_EXECUTION_STARTED = "queue_execution.started"
    QUEUE_EXECUTION_STOP_REQUESTED = "queue_execution.stop_requested"
    QUEUE_EXECUTION_STOP_CANCELLED = "queue_execution.stop_cancelled"
    QUEUE_EXECUTION_COMPLETED = "queue_execution.completed"
    QUEUE_EXECUTION_STOPPED = "queue_execution.stopped"
    QUEUE_EXECUTION_BLOCKED = "queue_execution.blocked"
    CONTROL_CLAIMED = "control.claimed"
    CONTROL_RELEASED = "control.released"
    CONTROL_TAKEN = "control.taken"
    PROPOSAL_SUBMITTED = "proposal.submitted"
    PROPOSAL_REVISED = "proposal.revised"
    PROPOSAL_WITHDRAWN = "proposal.withdrawn"
    PROPOSAL_REJECTED = "proposal.rejected"
    PROPOSAL_APPROVED = "proposal.approved"
    ACCESS_SUSPENDED = "access.suspended"
    ACCESS_RESTORED = "access.restored"
    WORKER_FENCED = "worker.fenced"
    WORKER_CLOSE_REQUESTED = "worker.close_requested"
    WORKER_OPEN_REQUESTED = "worker.open_requested"
    WORKER_DESTROY_REQUESTED = "worker.destroy_requested"
    WORKER_DESTROYED = "worker.destroyed"


class QueueExecutionState(StrEnum):
    """Where a queue execution is in its lifecycle.

    Attributes
    ----------
    RUNNING
        Running admitted operations, one at a time.
    STOPPING
        Will stop once the current operation finishes, unless the stop is cancelled.
    BLOCKED
        An attempt's outcome could not be proven; nothing is claimed until an operator acknowledges recovery,
        which stops the execution.
    COMPLETED
        Finished; no admitted operation is left to run. An execution kept open never completes.
    STOPPED
        Ended early, by a stop request, a failure under ``stop_on_failure``, an abort or a recovery
        acknowledgement; remaining work stays queued.
    """

    RUNNING = "running"
    STOPPING = "stopping"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    STOPPED = "stopped"


class FailurePolicy(StrEnum):
    """What a failed operation does to its queue execution.

    Attributes
    ----------
    STOP_ON_FAILURE
        A failed operation stops the queue.
    CONTINUE_ON_FAILURE
        A failed operation does not stop the queue.
    """

    STOP_ON_FAILURE = "stop_on_failure"
    CONTINUE_ON_FAILURE = "continue_on_failure"


class AttemptState(StrEnum):
    """Where an attempt is in its lifecycle.

    Attributes
    ----------
    CLAIMED
        Authorized to run; not started on the worker yet.
    RUNNING
        Running on the worker.
    SUCCEEDED
        Ran to completion.
    FAILED
        Ran and failed; will not be retried.
    ABORTED
        Stopped before finishing.
    UNKNOWN
        Its outcome could not be proven; later evidence from the manager may still record the real one.
    """

    CLAIMED = "claimed"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ABORTED = "aborted"
    UNKNOWN = "unknown"


class PauseOption(StrEnum):
    """How soon a running plan pauses.

    Attributes
    ----------
    DEFERRED
        At the plan's next checkpoint; a move or a wait in progress runs to its end first.
    IMMEDIATE
        At once, interrupting a move or a wait; the stronger of the two.
    """

    DEFERRED = "deferred"
    IMMEDIATE = "immediate"


class EndAction(StrEnum):
    """How a paused plan is ended.

    Attributes
    ----------
    STOP
        Ends it as a success, after its cleanup.
    ABORT
        Ends it as aborted, after its cleanup.
    HALT
        Ends it at once, without cleanup; it is recorded as aborted.
    """

    STOP = "stop"
    ABORT = "abort"
    HALT = "halt"


class ProposalState(StrEnum):
    """Where a proposal is in its lifecycle.

    Attributes
    ----------
    PENDING
        Waiting for an operator's decision; its proposer may still revise or withdraw it.
    WITHDRAWN
        Withdrawn by its proposer; will not run.
    REJECTED
        Refused by an operator; will not run.
    APPROVED
        Approved by an operator; its operations were added to the queue.
    """

    PENDING = "pending"
    WITHDRAWN = "withdrawn"
    REJECTED = "rejected"
    APPROVED = "approved"


class SuspensionKind(StrEnum):
    """What a suspension refuses.

    Attributes
    ----------
    PRINCIPAL
        Every request of one identity, whichever client it acts through.
    CLIENT
        Every request through one client application, whoever it acts for.
    """

    PRINCIPAL = "principal"
    CLIENT = "client"


@dataclass(frozen=True)
class OperationRecord:
    """One submitted unit of work; what to run never changes after submission.

    Attributes
    ----------
    operation_uid : str
        Identifies the operation for its whole life.
    operation_id : str
        Which catalog operation to run.
    operation_version : str
        Which version of that operation to run.
    parameters : dict
        Arguments to run it with.
    descriptor_sha256 : str
        Identifies the descriptor the parameters were validated against.
    submitted_by : str
        Who put it in the queue, by adding it or by approving its proposal.
    submitted_via : str
        Client application it was added or approved through.
    submitted_at : int
        When it was submitted.
    state : OperationState
        Where it is in its lifecycle.
    updated_at : int
        When its state last changed.
    replaced_by : str or None
        The operation that superseded it, if replaced.
    proposal_uid : str or None
        The proposal it was approved from; None if it was added directly.
    attempt_uid : str or None
        The attempt that executes it, once claimed; None while queued, or if it was cancelled or replaced.
    """

    operation_uid: str
    operation_id: str
    operation_version: str
    parameters: dict[str, Any]
    descriptor_sha256: str
    submitted_by: str
    submitted_via: str
    submitted_at: int
    state: OperationState
    updated_at: int
    replaced_by: str | None
    proposal_uid: str | None
    attempt_uid: str | None


@dataclass(frozen=True)
class QueueSnapshot:
    """The queue at one point in time.

    Attributes
    ----------
    revision : int
        Version of the queue; clients edit against it to detect concurrent changes.
    pending : tuple of OperationRecord
        Operations waiting to run, in the order they will run.
    """

    revision: int
    pending: tuple[OperationRecord, ...]


@dataclass(frozen=True)
class OperationSpec:
    """An operation to run and the descriptor its parameters were validated against.

    Attributes
    ----------
    operation_id : str
        Which catalog operation to run.
    operation_version : str
        Which version of that operation to run.
    parameters : dict
        Arguments to run it with.
    descriptor_sha256 : str
        Identifies the descriptor the parameters were validated against.
    """

    operation_id: str
    operation_version: str
    parameters: dict[str, Any]
    descriptor_sha256: str


@dataclass(frozen=True)
class ProposalRecord:
    """Work proposed for the queue; it runs only once an operator approves it.

    Attributes
    ----------
    proposal_uid : str
        Identifies the proposal for its whole life.
    version : int
        Starts at 1 and grows with each revision; decisions name the version they were based on.
    state : ProposalState
        Where it is in its lifecycle.
    note : str
        Why the work is proposed.
    operations : tuple of OperationSpec
        The operations to add to the queue, in order.
    proposed_by : str
        Who proposed it.
    proposed_via : str
        Client application its current version was proposed through.
    created_at : int
        When it was first proposed.
    updated_at : int
        When it last changed.
    decided_by : str or None
        Who approved or rejected it; None while undecided or if withdrawn.
    decided_via : str or None
        Client application it was approved or rejected through.
    decision_note : str or None
        Why it was rejected; None unless rejected.
    operation_uids : tuple of str or None
        The operations its approval added to the queue, in order; None unless approved.
    """

    proposal_uid: str
    version: int
    state: ProposalState
    note: str
    operations: tuple[OperationSpec, ...]
    proposed_by: str
    proposed_via: str
    created_at: int
    updated_at: int
    decided_by: str | None
    decided_via: str | None
    decision_note: str | None
    operation_uids: tuple[str, ...] | None


@dataclass(frozen=True)
class ControlRecord:
    """Who may change the queue and start it; held until released or taken, never expires.

    Attributes
    ----------
    control_uid : str
        Identifies this grant of control.
    holder : str
        Principal in control.
    acquired_at : int
        When control was claimed or taken.
    """

    control_uid: str
    holder: str
    acquired_at: int


@dataclass(frozen=True)
class SuspensionRecord:
    """An identity or client application whose requests are refused until the suspension is lifted.

    Attributes
    ----------
    kind : SuspensionKind
        Whether ``subject`` is an identity or a client application.
    subject : str
        The principal or client application suspended.
    note : str
        Why it was suspended.
    suspended_by : str
        Administrator who suspended it.
    suspended_via : str
        Client application the administrator acted through.
    suspended_at : int
        When it was suspended.
    """

    kind: SuspensionKind
    subject: str
    note: str
    suspended_by: str
    suspended_via: str
    suspended_at: int


@dataclass(frozen=True)
class WorkerRecord:
    """What operators asked of the worker environment.

    Attributes
    ----------
    held_closed : bool
        Whether the environment is to be closed once idle and not reopened.
    destroy_requested_at : int or None
        When a principal asked for the worker to be killed; None once RE Manager reports it gone, or if nobody
        asked.
    """

    held_closed: bool
    destroy_requested_at: int | None


@dataclass(frozen=True)
class QueueExecutionRecord:
    """One run of the queue; authorizes the scheduler to execute admitted operations.

    Attributes
    ----------
    queue_execution_uid : str
        Identifies the run.
    state : QueueExecutionState
        Where it is in its lifecycle.
    policy : FailurePolicy
        What a failed operation does to the run.
    started_by : str
        Who started it.
    started_via : str
        Client application it was started through.
    started_at : int
        When it started.
    updated_at : int
        When its state last changed.
    keep_open : bool
        Keeps running when the queue empties, until stopped.
    """

    queue_execution_uid: str
    state: QueueExecutionState
    policy: FailurePolicy
    started_by: str
    started_via: str
    started_at: int
    updated_at: int
    keep_open: bool


@dataclass(frozen=True)
class AttemptRecord:
    """One authorized execution of an operation.

    Attributes
    ----------
    attempt_uid : str
        Identifies the attempt.
    operation_uid : str
        Operation being executed.
    queue_execution_uid : str
        Queue execution that authorized it.
    state : AttemptState
        Where it is in its lifecycle.
    claimed_at : int
        When it was authorized.
    updated_at : int
        When its state last changed.
    item_uid : str or None
        The manager's identifier for the running item, once started.
    diagnostic : str or None
        Why it ended as it did, if known.
    traceback : str or None
        Python traceback of the failure as the worker reported it; None if it reported none.
    pause_requested : PauseOption or None
        Pause asked for and not yet satisfied by a resume.
    pause_requested_at : int or None
        When that pause was last asked for or escalated.
    resume_requested_at : int or None
        Resume asked for and not yet observed.
    end_requested : EndAction or None
        How a principal asked the paused plan to end; once set, never changes.
    end_requested_at : int or None
        When the end was asked for.
    paused_at : int or None
        When RE Manager was last seen paused on this attempt; None while it runs.
    """

    attempt_uid: str
    operation_uid: str
    queue_execution_uid: str
    state: AttemptState
    claimed_at: int
    updated_at: int
    item_uid: str | None
    diagnostic: str | None
    traceback: str | None
    pause_requested: PauseOption | None
    pause_requested_at: int | None
    resume_requested_at: int | None
    end_requested: EndAction | None
    end_requested_at: int | None
    paused_at: int | None


@dataclass(frozen=True)
class EventRecord:
    """Something that happened to the queue.

    Attributes
    ----------
    event_id : int
        Position in the event log; clients resume reading after it.
    timestamp : int
        When it happened.
    actor_kind : ActorKind
        What kind of actor caused it.
    actor_id : str
        Who caused it.
    client_id : str or None
        Client application a principal actor acted through; None for the scheduler and the system.
    event_type : EventType
        What happened.
    operation_uid : str or None
        The operation it happened to; None if it concerns the whole queue.
    queue_execution_uid : str or None
        The queue execution it concerns, if any.
    attempt_uid : str or None
        The attempt it concerns, if any.
    proposal_uid : str or None
        The proposal it concerns, if any.
    queue_revision : int
        Queue revision after it happened.
    payload : dict
        Details of what happened.
    """

    event_id: int
    timestamp: int
    actor_kind: ActorKind
    actor_id: str
    client_id: str | None
    event_type: EventType
    operation_uid: str | None
    queue_execution_uid: str | None
    attempt_uid: str | None
    proposal_uid: str | None
    queue_revision: int
    payload: dict[str, Any]


@dataclass(frozen=True)
class IdempotencyScope:
    """Identifies a request so that a retry gets the original response.

    Attributes
    ----------
    principal : str
        Who sent the request.
    method : str
        HTTP method of the request.
    path : str
        Resource the request targets.
    key : str
        Client-chosen key, the same on every retry of one request.
    """

    principal: str
    method: str
    path: str
    key: str


@dataclass(frozen=True)
class StoredResponse:
    """The original response to a request, replayed on retries.

    Attributes
    ----------
    status_code : int
        HTTP status of the response.
    body : dict
        Body of the response.
    etag : str or None
        Queue revision the response reflects, as an ETag, if any.
    """

    status_code: int
    body: dict[str, Any]
    etag: str | None


@dataclass(frozen=True)
class IdempotentResult:
    """Response to an idempotent request, and whether the request was a retry.

    Attributes
    ----------
    response : StoredResponse
        Response to send to the client.
    replayed : bool
        True if the request was a retry and nothing was executed.
    """

    response: StoredResponse
    replayed: bool
