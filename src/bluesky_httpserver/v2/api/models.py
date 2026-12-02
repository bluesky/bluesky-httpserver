"""Request bodies and response views of the v2 HTTP API.

Timestamps in views are RFC 3339 UTC strings; event payloads are passed through as the store recorded them.
Attribute docstrings become field descriptions in the OpenAPI document.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from ..catalog import Catalog, OperationDescriptor
from ..gateway import CatalogState, DispatchState, EnvironmentPresence, Readiness, WorkerReachability
from ..identity import Principal
from ..store import (
    ActorKind,
    AttemptRecord,
    AttemptState,
    ControlRecord,
    EndAction,
    EventRecord,
    EventType,
    FailurePolicy,
    OperationRecord,
    OperationSpec,
    OperationState,
    PauseOption,
    ProposalRecord,
    ProposalState,
    QueueExecutionRecord,
    QueueExecutionState,
    QueueSnapshot,
    SuspensionKind,
    SuspensionRecord,
    WorkerRecord,
)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

MAX_BATCH_OPERATIONS = 100
"""Most operations one batch or proposal may hold."""


def utc(microseconds: int) -> datetime:
    """Convert a store timestamp, in UTC microseconds since the Unix epoch, to an aware datetime."""
    return _EPOCH + timedelta(microseconds=microseconds)


def _optional_utc(microseconds: int | None) -> datetime | None:
    return None if microseconds is None else utc(microseconds)


def _not_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value


def _unique(values: list[str]) -> list[str]:
    if len(set(values)) != len(values):
        raise ValueError("must not repeat an operation")
    return values


_Note = Annotated[str, Field(min_length=1, max_length=1000), AfterValidator(_not_blank)]
"""Free text an operator records with an action; must not be blank."""


class _Model(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)


class _RequestBody(_Model):
    # Unknown fields are refused, so a client cannot name an actor or any other server-owned field.
    model_config = ConfigDict(extra="forbid")


class ControlRelease(_RequestBody):
    """Give up control, if the caller still holds the grant named."""

    control_uid: str
    """The grant to release; if the caller holds another grant, nothing is released."""


class ControlTakeover(_RequestBody):
    """Take control from its holder."""

    note: _Note
    """Why control is taken; recorded in the `control.taken` event."""


class SuspensionRequest(_RequestBody):
    """Refuse every request of an identity, or through a client application, until the suspension is lifted."""

    kind: SuspensionKind
    """`principal` to suspend an identity, whichever client it acts through; `client` to suspend a client
    application, whoever it acts for."""
    subject: str = Field(min_length=1, max_length=255)
    """The principal or client application, as named in tokens and events."""
    note: _Note
    """Why; recorded in the suspension and the `access.suspended` event."""


class SuspensionLift(_RequestBody):
    """Accept the requests of a suspended identity or client application again."""

    kind: SuspensionKind
    """Whether `subject` is an identity or a client application."""
    subject: str = Field(min_length=1, max_length=255)
    """The suspended principal or client application."""


class WorkerDestruction(_RequestBody):
    """Kill the worker as a last resort."""

    note: _Note
    """Why; recorded in the `worker.destroy_requested` event."""


class RecoveryAcknowledgement(_RequestBody):
    """Clear the dispatch block after an attempt's outcome could not be proven."""

    note: _Note
    """What the operator checked before clearing the block; recorded in the `worker.fenced` event."""


class OperationSubmission(_RequestBody):
    """An operation to queue: which catalog operation, and its parameters."""

    operation_id: str = Field(min_length=1)
    """`operation_id` of an operation in `GET /api/v2/catalog`."""
    operation_version: str = Field(min_length=1)
    """`operation_version` of that operation."""
    parameters: dict[str, Any]
    """Arguments; must match the operation's `parameters_schema`. NaN and infinite numbers are refused."""


class OperationInsertion(OperationSubmission):
    """An operation to queue, at the end or at a position."""

    position: int | None = Field(default=None, ge=0)
    """Queue index to insert at, 0 for the front; null appends."""


class OperationBatch(_RequestBody):
    """Operations to queue in one edit."""

    operations: list[OperationSubmission] = Field(min_length=1, max_length=MAX_BATCH_OPERATIONS)
    """In the order they should run; each must match the catalog."""
    position: int | None = Field(default=None, ge=0)
    """Queue index to insert the first at, 0 for the front; null appends."""


class OperationCancellation(_RequestBody):
    """Queued operations to cancel in one edit."""

    operation_uids: Annotated[list[str], Field(min_length=1, max_length=1000), AfterValidator(_unique)]
    """Queued operations, each once; if any is not queued, none is cancelled."""


class ReorderRequest(_RequestBody):
    """A new order for the queue."""

    operation_uids: list[str]
    """Every queued operation exactly once, in the order they should run."""


class QueueExecutionStart(_RequestBody):
    """Start running the queue."""

    policy: FailurePolicy = FailurePolicy.STOP_ON_FAILURE
    """Whether a failed operation stops the queue."""
    keep_open: bool = False
    """Keep running when the queue empties, running operations added later as they arrive, until stopped."""


class ProposalSubmission(_RequestBody):
    """Work proposed for the queue: why, and which operations to run, in order."""

    note: _Note
    """Why the work is proposed; shown to the operator who decides."""
    operations: list[OperationSubmission] = Field(min_length=1, max_length=MAX_BATCH_OPERATIONS)
    """Operations to append to the queue if approved, first to run first; each must match the catalog."""


class ProposalRevision(ProposalSubmission):
    """A new version of a pending proposal, replacing its note and operations."""

    version: int = Field(ge=1)
    """The version revised; refused with `stale_proposal` if it has changed."""


class ProposalVersion(_RequestBody):
    """A decision on a pending proposal, naming the version it is based on."""

    version: int = Field(ge=1)
    """The proposal version reviewed; refused with `stale_proposal` if it has changed."""


class ProposalRejection(ProposalVersion):
    """Refuse a pending proposal."""

    note: _Note
    """Why it is refused; recorded in the proposal and the `proposal.rejected` event."""


class OperationView(_Model):
    """One submitted operation, in any state."""

    operation_uid: str
    """Identifies the operation for its whole life."""
    operation_id: str
    """Which catalog operation it runs."""
    operation_version: str
    """Which version of that operation it runs."""
    parameters: dict[str, Any]
    """Arguments it runs with; never change after submission."""
    descriptor_sha256: str
    """Identifies the catalog descriptor the parameters were validated against."""
    submitted_by: str
    """Person who put it in the queue, by adding it or by approving its proposal."""
    submitted_via: str
    """Client application it was added or approved through."""
    submitted_at: datetime
    """When it was submitted."""
    state: OperationState
    """Where it is in its lifecycle."""
    updated_at: datetime
    """When its state last changed."""
    replaced_by: str | None
    """The operation that took its place, if it was replaced."""
    proposal_uid: str | None
    """Proposal it was approved from; null if added directly."""
    attempt_uid: str | None
    """The attempt that executes it, once claimed; null while queued, or if it was cancelled or replaced."""

    @classmethod
    def from_record(cls, record: OperationRecord) -> OperationView:
        return cls(
            operation_uid=record.operation_uid,
            operation_id=record.operation_id,
            operation_version=record.operation_version,
            parameters=record.parameters,
            descriptor_sha256=record.descriptor_sha256,
            submitted_by=record.submitted_by,
            submitted_via=record.submitted_via,
            submitted_at=utc(record.submitted_at),
            state=record.state,
            updated_at=utc(record.updated_at),
            replaced_by=record.replaced_by,
            proposal_uid=record.proposal_uid,
            attempt_uid=record.attempt_uid,
        )


class OperationList(_Model):
    """Several operations."""

    operations: list[OperationView]
    """The operations: newest first when listed, in the order given when added or cancelled."""


class QueueView(_Model):
    """The queued operations in the order they will run, and the revision they were read at."""

    revision: int
    """Queue revision; the response's `ETag` is `"qrev-<revision>"`."""
    operations: list[OperationView]
    """Queued operations, first to run first."""

    @classmethod
    def from_snapshot(cls, snapshot: QueueSnapshot) -> QueueView:
        return cls(
            revision=snapshot.revision,
            operations=[OperationView.from_record(record) for record in snapshot.pending],
        )


class ProposedOperationView(_Model):
    """One operation of a proposal."""

    operation_id: str
    """Which catalog operation it would run."""
    operation_version: str
    """Which version of that operation."""
    parameters: dict[str, Any]
    """Arguments it would run with."""
    descriptor_sha256: str
    """Identifies the catalog descriptor the parameters were validated against when proposed; approval
    validates them again against the current catalog."""

    @classmethod
    def from_record(cls, record: OperationSpec) -> ProposedOperationView:
        return cls(
            operation_id=record.operation_id,
            operation_version=record.operation_version,
            parameters=record.parameters,
            descriptor_sha256=record.descriptor_sha256,
        )


class ProposalView(_Model):
    """Work proposed for the queue; it runs only once an operator approves it."""

    proposal_uid: str
    """Identifies the proposal for its whole life."""
    version: int
    """Starts at 1 and grows with each revision; revising, withdrawing and deciding name it."""
    state: ProposalState
    """Where it is in its lifecycle."""
    note: str
    """Why the work is proposed."""
    operations: list[ProposedOperationView]
    """Operations to append to the queue if approved, first to run first."""
    proposed_by: str
    """Principal that proposed it."""
    proposed_via: str
    """Client application its current version was proposed through."""
    created_at: datetime
    """When it was first proposed."""
    updated_at: datetime
    """When it last changed."""
    decided_by: str | None
    """Principal that approved or rejected it; null while pending or if withdrawn."""
    decided_via: str | None
    """Client application it was approved or rejected through."""
    decision_note: str | None
    """Why it was rejected; null unless rejected."""
    operation_uids: list[str] | None
    """Operations its approval added to the queue, in order; null unless approved."""

    @classmethod
    def from_record(cls, record: ProposalRecord) -> ProposalView:
        return cls(
            proposal_uid=record.proposal_uid,
            version=record.version,
            state=record.state,
            note=record.note,
            operations=[ProposedOperationView.from_record(operation) for operation in record.operations],
            proposed_by=record.proposed_by,
            proposed_via=record.proposed_via,
            created_at=utc(record.created_at),
            updated_at=utc(record.updated_at),
            decided_by=record.decided_by,
            decided_via=record.decided_via,
            decision_note=record.decision_note,
            operation_uids=None if record.operation_uids is None else list(record.operation_uids),
        )


class ProposalList(_Model):
    """Proposals in one state, newest first."""

    proposals: list[ProposalView]
    """The proposals; empty when there are none."""


class ControlView(_Model):
    """Who may change the queue and start it; held until released or taken, never expires."""

    control_uid: str
    """Identifies this grant; name it when releasing to release only control you claimed."""
    holder: str
    """Principal in control; all of its sessions share it."""
    acquired_at: datetime
    """When it was claimed or taken."""

    @classmethod
    def from_record(cls, record: ControlRecord) -> ControlView:
        return cls(control_uid=record.control_uid, holder=record.holder, acquired_at=utc(record.acquired_at))


class ControlState(_Model):
    """Who holds control."""

    control: ControlView | None
    """The grant of control; null when nobody holds control."""


class SuspensionView(_Model):
    """An identity or client application whose requests are refused until the suspension is lifted."""

    kind: SuspensionKind
    """Whether `subject` is an identity or a client application."""
    subject: str
    """The suspended principal or client application."""
    note: str
    """Why it was suspended."""
    suspended_by: str
    """Administrator who suspended it."""
    suspended_via: str
    """Client application the administrator acted through."""
    suspended_at: datetime
    """When it was suspended."""

    @classmethod
    def from_record(cls, record: SuspensionRecord) -> SuspensionView:
        return cls(
            kind=record.kind,
            subject=record.subject,
            note=record.note,
            suspended_by=record.suspended_by,
            suspended_via=record.suspended_via,
            suspended_at=utc(record.suspended_at),
        )


class SuspensionList(_Model):
    """Every suspension, oldest first."""

    suspensions: list[SuspensionView]
    """The suspensions; empty when nothing is suspended."""


class WorkerView(_Model):
    """What operators asked of the worker environment."""

    held_closed: bool
    """Whether the environment is held closed: the controller closes it once idle and does not reopen it."""
    destroy_requested_at: datetime | None
    """When a destroy of the worker was asked for; null once RE Manager reports it gone, or if none was."""

    @classmethod
    def from_record(cls, record: WorkerRecord) -> WorkerView:
        return cls(held_closed=record.held_closed, destroy_requested_at=_optional_utc(record.destroy_requested_at))


class IdentityView(_Model):
    """Who the caller is, and what its requests may do."""

    principal: str
    """Stable identifier of the caller, as recorded in events."""
    client_id: str
    """Client application the token was issued to."""
    role: str | None
    """Claim value of the role requests may use (`QueueServer.Read`, `QueueServer.Propose`, `QueueServer.Operate`
    or `QueueServer.Admin`): the lowest of the identity's role, the token's delegated scope and the client's cap;
    null if none."""
    expires_at: datetime
    """When the token expires."""

    @classmethod
    def from_principal(cls, principal: Principal) -> IdentityView:
        return cls(
            principal=principal.id,
            client_id=principal.client_id,
            role=None if principal.role is None else principal.role.claim_value,
            expires_at=datetime.fromtimestamp(principal.expires_at, UTC),
        )


class QueueExecutionView(_Model):
    """One run of the queue."""

    queue_execution_uid: str
    """Identifies the run."""
    state: QueueExecutionState
    """Where it is in its lifecycle."""
    policy: FailurePolicy
    """Whether a failed operation stops it."""
    started_by: str
    """Principal that started it."""
    started_via: str
    """Client application it was started through."""
    started_at: datetime
    """When it started."""
    updated_at: datetime
    """When its state last changed."""
    keep_open: bool
    """Keeps running when the queue empties, until stopped."""

    @classmethod
    def from_record(cls, record: QueueExecutionRecord) -> QueueExecutionView:
        return cls(
            queue_execution_uid=record.queue_execution_uid,
            state=record.state,
            policy=record.policy,
            started_by=record.started_by,
            started_via=record.started_via,
            started_at=utc(record.started_at),
            updated_at=utc(record.updated_at),
            keep_open=record.keep_open,
        )


class AttemptView(_Model):
    """One authorized execution of an operation."""

    attempt_uid: str
    """Identifies the attempt."""
    operation_uid: str
    """Operation being executed."""
    queue_execution_uid: str
    """Queue execution that authorized it."""
    state: AttemptState
    """Where it is in its lifecycle."""
    claimed_at: datetime
    """When it was authorized."""
    updated_at: datetime
    """When its state last changed."""
    item_uid: str | None
    """The manager's identifier for the running item, once started."""
    diagnostic: str | None
    """Why it ended as it did, if known."""
    traceback: str | None
    """Python traceback of the failure; null unless the worker reported one."""
    pause_requested: PauseOption | None
    """Pause asked for and not yet satisfied by a resume: `deferred` or `immediate`."""
    pause_requested_at: datetime | None
    """When that pause was last asked for or escalated."""
    resume_requested_at: datetime | None
    """When a resume was asked for; null once RE Manager reports the operation running again."""
    end_requested: EndAction | None
    """How a principal asked the paused operation to end: `stop`, `abort` or `halt`; once set, never changes."""
    end_requested_at: datetime | None
    """When the end was asked for."""
    paused_at: datetime | None
    """When RE Manager was last seen paused on the attempt; null while it runs."""
    current_run_uids: list[str] | None
    """Bluesky runs a running attempt has opened so far, as RE Manager last reported them; null for an attempt
    that is not running, or whose runs RE Manager has not reported yet. A finished attempt's runs are the
    `run_uids` of its last event."""

    @classmethod
    def from_record(cls, record: AttemptRecord, current_run_uids: Sequence[str] | None = None) -> AttemptView:
        return cls(
            attempt_uid=record.attempt_uid,
            operation_uid=record.operation_uid,
            queue_execution_uid=record.queue_execution_uid,
            state=record.state,
            claimed_at=utc(record.claimed_at),
            updated_at=utc(record.updated_at),
            item_uid=record.item_uid,
            diagnostic=record.diagnostic,
            traceback=record.traceback,
            pause_requested=record.pause_requested,
            pause_requested_at=_optional_utc(record.pause_requested_at),
            resume_requested_at=_optional_utc(record.resume_requested_at),
            end_requested=record.end_requested,
            end_requested_at=_optional_utc(record.end_requested_at),
            paused_at=_optional_utc(record.paused_at),
            current_run_uids=None if current_run_uids is None else list(current_run_uids),
        )


class AttemptPause(_RequestBody):
    """Pause a running operation."""

    option: PauseOption = PauseOption.DEFERRED
    """`deferred` pauses at the plan's next checkpoint; `immediate` interrupts a move or wait at once."""


class ActiveExecutionView(_Model):
    """What runs now: the queue execution and its live attempt, which the stop routes take."""

    queue_execution: QueueExecutionView | None
    """The running or stopping queue execution; null if the queue is not running."""
    live_attempt: AttemptView | None
    """The claimed or running attempt; null if no operation is being executed."""


class EventView(_Model):
    """Something that happened to the queue."""

    event_id: int
    """Position in the event log; pass the last one received as `after` or `Last-Event-ID` to resume."""
    timestamp: datetime
    """When it happened."""
    actor_kind: ActorKind
    """What kind of actor caused it."""
    actor_id: str
    """Who caused it: a principal, or the queue execution the scheduler acted for."""
    client_id: str | None
    """Client application a principal acted through; null for the scheduler and the system."""
    event_type: EventType
    """What happened."""
    operation_uid: str | None
    """The operation it happened to; null if it concerns the whole queue."""
    queue_execution_uid: str | None
    """The queue execution it concerns, if any."""
    attempt_uid: str | None
    """The attempt it concerns, if any."""
    proposal_uid: str | None
    """The proposal it concerns, if any."""
    queue_revision: int
    """Queue revision after it happened."""
    payload: dict[str, Any]
    """Details, as recorded; timestamps in it are integer microseconds since the Unix epoch."""

    @classmethod
    def from_record(cls, record: EventRecord) -> EventView:
        return cls(
            event_id=record.event_id,
            timestamp=utc(record.timestamp),
            actor_kind=record.actor_kind,
            actor_id=record.actor_id,
            client_id=record.client_id,
            event_type=record.event_type,
            operation_uid=record.operation_uid,
            queue_execution_uid=record.queue_execution_uid,
            attempt_uid=record.attempt_uid,
            proposal_uid=record.proposal_uid,
            queue_revision=record.queue_revision,
            payload=record.payload,
        )


class EventPage(_Model):
    """Consecutive events from the log."""

    events: list[EventView]
    """Events in `event_id` order; empty when there is nothing newer."""


class DescriptorView(_Model):
    """An operation clients may submit, and the JSON Schema of its parameters."""

    operation_id: str
    """Names the operation."""
    operation_version: str
    """Version of the operation; a changed parameter contract gets a new version."""
    parameters_schema: dict[str, Any]
    """JSON Schema (draft 2020-12) that the `parameters` of a submission must match."""
    devices: dict[str, list[str]]
    """For each device parameter, the device ids it accepts."""
    descriptor_sha256: str
    """Identifies this descriptor; recorded with every operation submitted against it."""

    @classmethod
    def from_descriptor(cls, descriptor: OperationDescriptor) -> DescriptorView:
        return cls(
            operation_id=descriptor.operation_id,
            operation_version=descriptor.operation_version,
            parameters_schema=dict(descriptor.parameters_schema),
            devices={name: sorted(ids) for name, ids in descriptor.devices.items()},
            descriptor_sha256=descriptor.sha256,
        )


class CatalogView(_Model):
    """The operations clients may submit now."""

    catalog_sha256: str
    """Identifies the whole catalog; changes when any operation is added, removed or changed."""
    operations: list[DescriptorView]
    """Sorted by `operation_id`, then `operation_version`."""

    @classmethod
    def from_catalog(cls, catalog: Catalog) -> CatalogView:
        return cls(
            catalog_sha256=catalog.sha256,
            operations=[DescriptorView.from_descriptor(descriptor) for descriptor in catalog.descriptors],
        )


class HealthView(_Model):
    """The server is up."""

    status: Literal["ok"]


class ReadinessView(_Model):
    """Whether the controller can run work now, and if not, why."""

    ready: bool
    """True only when every other field is in its ready state."""
    worker: WorkerReachability
    """Whether RE Manager answers and refuses queue control from anyone but the controller; ready when
    `reachable`."""
    environment: EnvironmentPresence
    """Whether the worker environment is open; `unknown` while RE Manager is unreachable, `destroying` while a
    destroy of the worker is pending, `closed` while operators hold it closed. Ready when `present`."""
    catalog: CatalogState
    """`incompatible` if a queued or live operation was validated against a descriptor the worker no longer
    offers; `unavailable` before the catalog is first loaded. Ready when `compatible`."""
    dispatch: DispatchState
    """`blocked` after an attempt's outcome could not be proven, until `POST /api/v2/recovery/acknowledge`;
    `paused` while the running operation is paused, until it is resumed or ended. Ready when `open`."""

    @classmethod
    def from_readiness(cls, readiness: Readiness) -> ReadinessView:
        return cls(
            ready=readiness.ready,
            worker=readiness.worker,
            environment=readiness.environment,
            catalog=readiness.catalog,
            dispatch=readiness.dispatch,
        )


class ErrorBody(_Model):
    """Why a request failed."""

    code: str
    """Stable, machine-readable reason; branch on this."""
    message: str
    """Human-readable explanation."""
    details: dict[str, Any] | None
    """Code-specific data, if any."""
    request_id: str
    """Identifies the request; the same as the response's `X-Request-ID` header."""


class ErrorEnvelope(_Model):
    """Body of every error response."""

    error: ErrorBody
