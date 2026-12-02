"""Durable SQLite store of the v2 controller.

Every successful change is one SQLite transaction holding the domain change and its events. Every change of the
queue, its operations, executions or attempts bumps ``queue_revision`` exactly once and stamps its events with the
new revision. Changes of control, of access and of the worker environment, and changes of proposals other than
approval, stamp theirs with the current revision. A rejected change writes nothing.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Coroutine, Mapping, Sequence
from pathlib import Path
from typing import Any, TypeVar

import aiosqlite

from .errors import (
    AlreadySuspended,
    AttemptEnding,
    AttemptNotFound,
    AttemptNotLive,
    AttemptNotPaused,
    ControlHeld,
    ControlRequired,
    DispatchBlocked,
    ExecutionActive,
    ExecutionNotFound,
    ExecutionNotRunning,
    ExecutionNotStopping,
    IdempotencyConflict,
    InvalidAttemptTransition,
    InvalidPosition,
    InvalidReorder,
    MigrationRequired,
    NotBlocked,
    NotProposer,
    OperationNotFound,
    OperationNotPending,
    ProposalNotFound,
    ProposalNotPending,
    QueueEmpty,
    SelfSuspension,
    StaleProposal,
    StaleRevision,
    StoreError,
    SuspensionNotFound,
    WorkerHeldClosed,
)
from .files import applied_version, check_application_id, lock_store, store_paths
from .migrations import APPLICATION_ID, MIGRATIONS, Migration
from .records import (
    ActorKind,
    AttemptRecord,
    AttemptState,
    ControlRecord,
    EndAction,
    EventRecord,
    EventType,
    FailurePolicy,
    IdempotencyScope,
    IdempotentResult,
    OperationRecord,
    OperationSpec,
    OperationState,
    PauseOption,
    ProposalRecord,
    ProposalState,
    QueueExecutionRecord,
    QueueExecutionState,
    QueueSnapshot,
    StoredResponse,
    SuspensionKind,
    SuspensionRecord,
    WorkerRecord,
)

T = TypeVar("T")

# Terminal attempt states and the event recording each.
_TERMINAL_ATTEMPT_EVENTS: Mapping[AttemptState, EventType] = {
    AttemptState.SUCCEEDED: EventType.OPERATION_SUCCEEDED,
    AttemptState.FAILED: EventType.OPERATION_FAILED,
    AttemptState.ABORTED: EventType.OPERATION_ABORTED,
    AttemptState.UNKNOWN: EventType.OPERATION_UNKNOWN,
}

# Outcomes later evidence may record for an unknown attempt.
_PROVEN_OUTCOMES = frozenset({AttemptState.SUCCEEDED, AttemptState.FAILED, AttemptState.ABORTED})

# Operations with the attempt that executes each, if claimed; there is at most one per operation.
_OPERATIONS = (
    "SELECT o.*, a.attempt_uid AS attempt_uid FROM operations o"
    " LEFT JOIN attempts a ON a.operation_uid = o.operation_uid"
)


def _utc_microseconds() -> int:
    return time.time_ns() // 1_000


def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


async def _run_to_completion(coro: Coroutine[Any, Any, T]) -> T:
    """Run ``coro`` in its own task and wait for it even if the caller is cancelled meanwhile.

    A cancellation of the caller is re-raised once ``coro`` has finished.
    """
    task = asyncio.ensure_future(coro)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait((task,))
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        raise cancelled from (None if task.cancelled() else task.exception())
    return task.result()


async def _fetchone(conn: aiosqlite.Connection, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
    cursor = await conn.execute(sql, params)
    try:
        return await cursor.fetchone()
    finally:
        await cursor.close()


async def _fetchrow(conn: aiosqlite.Connection, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row:
    """`_fetchone` for queries that always return a row: pragmas, aggregates, invariant lookups."""
    row = await _fetchone(conn, sql, params)
    assert row is not None, sql
    return row


async def _fetchall(conn: aiosqlite.Connection, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
    cursor = await conn.execute(sql, params)
    try:
        return list(await cursor.fetchall())
    finally:
        await cursor.close()


def _row_to_operation(row: sqlite3.Row) -> OperationRecord:
    return OperationRecord(
        operation_uid=row["operation_uid"],
        operation_id=row["operation_id"],
        operation_version=row["operation_version"],
        parameters=json.loads(row["parameters_json"]),
        descriptor_sha256=row["descriptor_sha256"],
        submitted_by=row["submitted_by"],
        submitted_via=row["submitted_via"],
        submitted_at=row["submitted_at"],
        state=OperationState(row["state"]),
        updated_at=row["updated_at"],
        replaced_by=row["replaced_by"],
        proposal_uid=row["proposal_uid"],
        attempt_uid=row["attempt_uid"],
    )


def _row_to_proposal(row: sqlite3.Row) -> ProposalRecord:
    operation_uids = row["operation_uids_json"]
    return ProposalRecord(
        proposal_uid=row["proposal_uid"],
        version=row["version"],
        state=ProposalState(row["state"]),
        note=row["note"],
        operations=tuple(OperationSpec(**operation) for operation in json.loads(row["operations_json"])),
        proposed_by=row["proposed_by"],
        proposed_via=row["proposed_via"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        decided_by=row["decided_by"],
        decided_via=row["decided_via"],
        decision_note=row["decision_note"],
        operation_uids=None if operation_uids is None else tuple(json.loads(operation_uids)),
    )


def _row_to_control(row: sqlite3.Row) -> ControlRecord:
    return ControlRecord(
        control_uid=row["control_uid"],
        holder=row["holder"],
        acquired_at=row["acquired_at"],
    )


def _row_to_suspension(row: sqlite3.Row) -> SuspensionRecord:
    return SuspensionRecord(
        kind=SuspensionKind(row["kind"]),
        subject=row["subject"],
        note=row["note"],
        suspended_by=row["suspended_by"],
        suspended_via=row["suspended_via"],
        suspended_at=row["suspended_at"],
    )


def _row_to_execution(row: sqlite3.Row) -> QueueExecutionRecord:
    return QueueExecutionRecord(
        queue_execution_uid=row["queue_execution_uid"],
        state=QueueExecutionState(row["state"]),
        policy=FailurePolicy(row["policy"]),
        started_by=row["started_by"],
        started_via=row["started_via"],
        started_at=row["started_at"],
        updated_at=row["updated_at"],
        keep_open=bool(row["keep_open"]),
    )


def _row_to_attempt(row: sqlite3.Row) -> AttemptRecord:
    return AttemptRecord(
        attempt_uid=row["attempt_uid"],
        operation_uid=row["operation_uid"],
        queue_execution_uid=row["queue_execution_uid"],
        state=AttemptState(row["state"]),
        claimed_at=row["claimed_at"],
        updated_at=row["updated_at"],
        item_uid=row["item_uid"],
        diagnostic=row["diagnostic"],
        traceback=row["traceback"],
        pause_requested=None if row["pause_requested"] is None else PauseOption(row["pause_requested"]),
        pause_requested_at=row["pause_requested_at"],
        resume_requested_at=row["resume_requested_at"],
        end_requested=None if row["end_requested"] is None else EndAction(row["end_requested"]),
        end_requested_at=row["end_requested_at"],
        paused_at=row["paused_at"],
    )


def _row_to_event(row: sqlite3.Row) -> EventRecord:
    return EventRecord(
        event_id=row["event_id"],
        timestamp=row["timestamp"],
        actor_kind=ActorKind(row["actor_kind"]),
        actor_id=row["actor_id"],
        client_id=row["client_id"],
        event_type=EventType(row["event_type"]),
        operation_uid=row["operation_uid"],
        queue_execution_uid=row["queue_execution_uid"],
        attempt_uid=row["attempt_uid"],
        proposal_uid=row["proposal_uid"],
        queue_revision=row["queue_revision"],
        payload=json.loads(row["payload_json"]),
    )


async def _apply_migration(conn: aiosqlite.Connection, migration: Migration, clock: Callable[[], int]) -> None:
    await conn.execute("BEGIN IMMEDIATE")
    try:
        for statement in migration.statements:
            await conn.execute(statement)
        await conn.execute(
            "INSERT INTO schema_migrations(version, checksum, applied_at) VALUES (?, ?, ?)",
            (migration.version, migration.checksum, clock()),
        )
        await conn.commit()
    except BaseException:
        await conn.rollback()
        raise


async def _prepare_schema(
    conn: aiosqlite.Connection,
    path: Path,
    migrations: Sequence[Migration],
    allow_migrate: bool,
    clock: Callable[[], int],
) -> None:
    """Verify the identity and migration history of the database at ``path`` and bring it up to date."""
    app_id = (await _fetchrow(conn, "PRAGMA application_id"))[0]
    has_tables = (
        await _fetchone(
            conn, "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
        )
        is not None
    )
    check_application_id(path, app_id, has_tables)
    if not has_tables:
        # A crash before migration 1 commits leaves an empty, tagged file, which is treated as new.
        await conn.execute(f"PRAGMA application_id = {APPLICATION_ID}")

    mode = (await _fetchrow(conn, "PRAGMA journal_mode=WAL"))[0]
    if mode != "wal":
        raise StoreError(f"SQLite refused WAL journal mode for {path}: {mode}")
    await conn.execute("PRAGMA synchronous=FULL")

    if not has_tables:
        pending = migrations
    else:
        history_table = await _fetchone(
            conn, "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        )
        history: list[tuple[int, str]] | None = None
        if history_table is not None:
            rows = await _fetchall(conn, "SELECT version, checksum FROM schema_migrations ORDER BY version")
            history = [(row["version"], row["checksum"]) for row in rows]
        current = applied_version(path, history, migrations)
        pending = migrations[current:]
        if pending and not allow_migrate:
            raise MigrationRequired(current, len(migrations))

    for migration in pending:
        await _apply_migration(conn, migration, clock)


class Store:
    """Exclusive, durable owner of the controller queue. Construct with `Store.open`.

    All access is serialized on one connection. Methods must not be called from inside a
    `Store.write` callback; use its `Transaction` argument instead.
    """

    def __init__(
        self,
        path: Path,
        lock_path: Path,
        conn: aiosqlite.Connection,
        lock_fd: int,
        clock: Callable[[], int],
        last_event_id: int,
    ):
        self.path = path
        self.lock_path = lock_path
        self._conn: aiosqlite.Connection | None = conn
        self._lock_fd: int | None = lock_fd
        self._clock = clock
        self._lock = asyncio.Lock()
        self._writer_task: asyncio.Task[Any] | None = None
        self._last_event_id = last_event_id
        self._event_published = asyncio.Event()

    @classmethod
    async def open(
        cls,
        path: str | os.PathLike[str],
        *,
        allow_migrate: bool = False,
        migrations: Sequence[Migration] = MIGRATIONS,
        clock: Callable[[], int] = _utc_microseconds,
    ) -> Store:
        """Open the store at ``path``, creating it if new, and hold it exclusively until `close`.

        A sibling ``<name>.lock`` file is held with ``flock`` while the store is open.

        Parameters
        ----------
        path : str or os.PathLike
            Database file; its parent directory must exist.
        allow_migrate : bool, optional
            Apply pending migrations to an existing store.
        migrations : sequence of Migration, optional
            Schema migrations in version order.
        clock : callable, optional
            Returns the current time in UTC microseconds.

        Returns
        -------
        Store

        Raises
        ------
        StoreLocked
            The store is already open, in this or another process.
        NotAStore
            ``path`` is an SQLite file of another application.
        SchemaMismatch
            The migration history was altered or is newer than ``migrations``.
        MigrationRequired
            Migrations are pending and ``allow_migrate`` is false.
        """
        store_path, lock_path = store_paths(path)
        lock_fd = lock_store(store_path, lock_path)
        conn: aiosqlite.Connection | None = None
        try:
            conn = await aiosqlite.connect(store_path, isolation_level=None)
            conn.row_factory = sqlite3.Row
            await conn.execute("PRAGMA foreign_keys=ON")
            await _prepare_schema(conn, store_path, migrations, allow_migrate, clock)
            last_event_id = (await _fetchrow(conn, "SELECT COALESCE(MAX(event_id), 0) FROM events"))[0]
        except BaseException:
            if conn is not None:
                await conn.close()
            os.close(lock_fd)
            raise
        return cls(store_path, lock_path, conn, lock_fd, clock, last_event_id)

    async def close(self) -> None:
        """Close the store and release its lock.

        Waits for a running transaction; further calls have no effect.
        """
        self._check_not_in_write()
        async with self._lock:
            conn, lock_fd = self._conn, self._lock_fd
            if conn is None or lock_fd is None:  # set and cleared together
                return
            self._conn = self._lock_fd = None
            try:
                await conn.close()
            finally:
                os.close(lock_fd)

    async def read(self, fn: Callable[[ReadTransaction], Awaitable[T]]) -> T:
        """Run ``fn`` against a consistent view of the store.

        Parameters
        ----------
        fn : callable
            Coroutine function receiving a `ReadTransaction` that is valid only until ``fn`` returns.

        Returns
        -------
        T
            The result of ``fn``.
        """
        # Holding the store lock gives reads a consistent view: every write runs under it.
        self._check_not_in_write()
        async with self._lock:
            tx = ReadTransaction(self._connection(), self._clock())
            try:
                return await fn(tx)
            finally:
                tx._active = False

    async def events_after(self, after: int = 0, limit: int = 100) -> list[EventRecord]:
        """Return committed events in ``event_id`` order.

        Parameters
        ----------
        after : int, optional
            Return only events with ``event_id > after``.
        limit : int, optional
            Maximum number of events.

        Returns
        -------
        list of EventRecord
        """
        self._check_not_in_write()
        async with self._lock:
            rows = await _fetchall(
                self._connection(),
                "SELECT * FROM events WHERE event_id > ? ORDER BY event_id LIMIT ?",
                (after, limit),
            )
        return [_row_to_event(row) for row in rows]

    async def write(self, fn: Callable[[Transaction], Awaitable[T]]) -> T:
        """Run ``fn`` in one transaction: commit if it returns, roll back if it raises.

        If the caller is cancelled once the commit has started, the commit and the publication of its
        events still complete before the cancellation propagates.

        Parameters
        ----------
        fn : callable
            Coroutine function receiving a `Transaction` that is valid only until ``fn`` returns.

        Returns
        -------
        T
            The result of ``fn``.
        """
        self._check_not_in_write()
        async with self._lock:
            conn = self._connection()
            self._writer_task = asyncio.current_task()
            tx = Transaction(conn, self._clock())
            # aiosqlite executes every queued request even if its awaiter is cancelled, so any exception
            # after BEGIN is queued, cancellation included, must roll back before the lock is released.
            try:
                await conn.execute("BEGIN IMMEDIATE")
                result = await fn(tx)
                last_event_id = (
                    (await _fetchrow(conn, "SELECT MAX(event_id) FROM events"))[0] if tx._inserted_events else None
                )
            except BaseException:
                await conn.rollback()
                raise
            finally:
                tx._active = False
                self._writer_task = None
            await _run_to_completion(self._commit(conn, last_event_id))
        return result

    async def write_idempotent(
        self,
        scope: IdempotencyScope,
        request_hash: str,
        fn: Callable[[Transaction], Awaitable[StoredResponse]],
    ) -> IdempotentResult:
        """Run ``fn`` at most once per idempotency scope and replay its response on repeats.

        The response is recorded in the same transaction as ``fn``'s changes, so if ``fn`` raises,
        nothing is recorded and a retry runs ``fn`` again.

        Parameters
        ----------
        scope : IdempotencyScope
            Principal, method, path and idempotency key of the request.
        request_hash : str
            Opaque request fingerprint, compared for equality only.
        fn : callable
            Coroutine function receiving a `Transaction`; returns the response to record.

        Returns
        -------
        IdempotentResult
            The response, and whether it was replayed instead of running ``fn``.

        Raises
        ------
        IdempotencyConflict
            ``scope`` was already used with a different ``request_hash``.
        """

        async def run(tx: Transaction) -> IdempotentResult:
            stored = await tx._idempotent_response(scope, request_hash)
            if stored is not None:
                return IdempotentResult(stored, replayed=True)
            response = await fn(tx)
            await tx._record_idempotent_response(scope, request_hash, response)
            return IdempotentResult(response, replayed=False)

        return await self.write(run)

    async def wait_for_event(self, after: int) -> int:
        """Wait until an event newer than ``after`` is committed.

        Returns immediately if one already exists. Callers apply their own timeout.

        Parameters
        ----------
        after : int
            Event ID cursor.

        Returns
        -------
        int
            The latest committed event ID.
        """
        while self._last_event_id <= after:
            await self._event_published.wait()
        return self._last_event_id

    async def _commit(self, conn: aiosqlite.Connection, last_event_id: int | None) -> None:
        try:
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        if last_event_id is not None:
            # Synchronous, so a committed event is always published; serialized writers keep it increasing.
            self._last_event_id = last_event_id
            self._event_published.set()
            # Create a fresh event so each waiter is awoken a single time
            self._event_published = asyncio.Event()

    def _check_not_in_write(self) -> None:
        # The store lock is not reentrant: calling back into the store from a write callback would deadlock.
        if self._writer_task is asyncio.current_task():
            raise RuntimeError("Store method called inside Store.write(); use the Transaction argument")

    def _connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError(f"store {self.path} is closed")
        return self._conn


class ReadTransaction:
    """Reads inside one `Store.read` or `Store.write` call; valid only until the call returns.

    Time stands still during the call: every timestamp is written at the instant the call started.
    """

    def __init__(self, conn: aiosqlite.Connection, now: int):
        self._conn = conn
        self._now = now
        self._active = True

    async def queue(self) -> QueueSnapshot:
        """Return the queue revision and the queued operations in order.

        Returns
        -------
        QueueSnapshot
        """
        self._require_active()
        rows = await _fetchall(
            self._conn,
            "SELECT o.*, a.attempt_uid AS attempt_uid FROM queue_entries q"
            " JOIN operations o ON o.operation_uid = q.operation_uid"
            " LEFT JOIN attempts a ON a.operation_uid = o.operation_uid ORDER BY q.position",
        )
        return QueueSnapshot(await self._revision(), tuple(_row_to_operation(row) for row in rows))

    async def operation(self, operation_uid: str) -> OperationRecord:
        """Return one operation in any state.

        Parameters
        ----------
        operation_uid : str
            Operation to look up.

        Returns
        -------
        OperationRecord

        Raises
        ------
        OperationNotFound
            ``operation_uid`` does not exist.
        """
        self._require_active()
        row = await _fetchone(self._conn, f"{_OPERATIONS} WHERE o.operation_uid=?", (operation_uid,))
        if row is None:
            raise OperationNotFound(operation_uid)
        return _row_to_operation(row)

    async def operations(
        self,
        *,
        states: Collection[OperationState] = (),
        submitted_by: str | None = None,
        before: str | None = None,
        limit: int = 100,
    ) -> list[OperationRecord]:
        """Return operations in any state, newest first.

        Parameters
        ----------
        states : collection of OperationState, optional
            Return only operations in these states; every state if empty.
        submitted_by : str, optional
            Return only operations this principal put in the queue.
        before : str, optional
            Return only operations added before this one, to page back from the last one returned.
        limit : int, optional
            Most operations to return.

        Returns
        -------
        list of OperationRecord
            In the order they were added, newest first.

        Raises
        ------
        OperationNotFound
            ``before`` does not exist.
        """
        self._require_active()
        conditions: list[str] = []
        params: list[Any] = []
        if states:
            conditions.append(f"o.state IN ({', '.join('?' for _ in states)})")
            params.extend(state.value for state in states)
        if submitted_by is not None:
            conditions.append("o.submitted_by = ?")
            params.append(submitted_by)
        if before is not None:
            row = await _fetchone(self._conn, "SELECT seq FROM operations WHERE operation_uid=?", (before,))
            if row is None:
                raise OperationNotFound(before)
            conditions.append("o.seq < ?")
            params.append(row["seq"])
        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        rows = await _fetchall(self._conn, f"{_OPERATIONS}{where} ORDER BY o.seq DESC LIMIT ?", (*params, limit))
        return [_row_to_operation(row) for row in rows]

    async def control(self) -> ControlRecord | None:
        """Return who holds control.

        Returns
        -------
        ControlRecord or None
            The grant of control, or None if nobody holds it.
        """
        self._require_active()
        row = await _fetchone(self._conn, "SELECT * FROM control")
        return None if row is None else _row_to_control(row)

    async def proposal(self, proposal_uid: str) -> ProposalRecord:
        """Return one proposal in any state.

        Parameters
        ----------
        proposal_uid : str
            Proposal to look up.

        Returns
        -------
        ProposalRecord

        Raises
        ------
        ProposalNotFound
            ``proposal_uid`` does not exist.
        """
        self._require_active()
        row = await _fetchone(self._conn, "SELECT * FROM proposals WHERE proposal_uid=?", (proposal_uid,))
        if row is None:
            raise ProposalNotFound(proposal_uid)
        return _row_to_proposal(row)

    async def proposals(
        self, state: ProposalState = ProposalState.PENDING, limit: int = 100
    ) -> list[ProposalRecord]:
        """Return the proposals in ``state``, newest first.

        Parameters
        ----------
        state : ProposalState, optional
            Which proposals to return.
        limit : int, optional
            Most proposals to return.

        Returns
        -------
        list of ProposalRecord
        """
        self._require_active()
        rows = await _fetchall(
            self._conn,
            "SELECT * FROM proposals WHERE state=? ORDER BY created_at DESC, proposal_uid DESC LIMIT ?",
            (state.value, limit),
        )
        return [_row_to_proposal(row) for row in rows]

    async def suspensions(self) -> list[SuspensionRecord]:
        """Return every suspension, oldest first."""
        self._require_active()
        rows = await _fetchall(self._conn, "SELECT * FROM suspensions ORDER BY suspended_at, kind, subject")
        return [_row_to_suspension(row) for row in rows]

    async def suspension_of(self, principal: str, client_id: str) -> SuspensionRecord | None:
        """Return the suspension that refuses ``principal`` acting through ``client_id``, if any.

        Parameters
        ----------
        principal : str
            The caller's identity.
        client_id : str
            The client application it acts through.

        Returns
        -------
        SuspensionRecord or None
            The identity's suspension if it has one, else the client's; None if neither is suspended.
        """
        self._require_active()
        row = await _fetchone(
            self._conn,
            "SELECT * FROM suspensions WHERE (kind='principal' AND subject=?) OR (kind='client' AND subject=?)"
            " ORDER BY kind DESC LIMIT 1",
            (principal, client_id),
        )
        return None if row is None else _row_to_suspension(row)

    async def queue_execution(self, queue_execution_uid: str) -> QueueExecutionRecord:
        """Return one queue execution in any state.

        Parameters
        ----------
        queue_execution_uid : str
            Queue execution to look up.

        Returns
        -------
        QueueExecutionRecord

        Raises
        ------
        ExecutionNotFound
            ``queue_execution_uid`` does not exist.
        """
        self._require_active()
        row = await _fetchone(
            self._conn, "SELECT * FROM queue_executions WHERE queue_execution_uid=?", (queue_execution_uid,)
        )
        if row is None:
            raise ExecutionNotFound(queue_execution_uid)
        return _row_to_execution(row)

    async def attempt(self, attempt_uid: str) -> AttemptRecord:
        """Return one attempt in any state.

        Parameters
        ----------
        attempt_uid : str
            Attempt to look up.

        Returns
        -------
        AttemptRecord

        Raises
        ------
        AttemptNotFound
            ``attempt_uid`` does not exist.
        """
        self._require_active()
        row = await _fetchone(self._conn, "SELECT * FROM attempts WHERE attempt_uid=?", (attempt_uid,))
        if row is None:
            raise AttemptNotFound(attempt_uid)
        return _row_to_attempt(row)

    async def live_attempt(self) -> AttemptRecord | None:
        """Return the claimed or running attempt; None if there is none. There is at most one."""
        self._require_active()
        row = await _fetchone(self._conn, "SELECT * FROM attempts WHERE state IN ('claimed', 'running')")
        return None if row is None else _row_to_attempt(row)

    async def unknown_attempts(self) -> list[AttemptRecord]:
        """Return the attempts whose outcome could not be proven, in the order they were claimed."""
        self._require_active()
        rows = await _fetchall(
            self._conn, "SELECT * FROM attempts WHERE state='unknown' ORDER BY claimed_at, attempt_uid"
        )
        return [_row_to_attempt(row) for row in rows]

    async def blocked_execution(self) -> QueueExecutionRecord | None:
        """Return the blocked queue execution; None if dispatch is not blocked. There is at most one."""
        self._require_active()
        row = await _fetchone(self._conn, "SELECT * FROM queue_executions WHERE state='blocked'")
        return None if row is None else _row_to_execution(row)

    async def active_execution(self) -> QueueExecutionRecord | None:
        """Return the running or stopping queue execution; None if there is none. There is at most one."""
        self._require_active()
        row = await _fetchone(self._conn, "SELECT * FROM queue_executions WHERE state IN ('running', 'stopping')")
        return None if row is None else _row_to_execution(row)

    async def active_descriptors(self) -> list[tuple[str, str, str]]:
        """Return the descriptors that queued, claimed and running operations were validated against.

        Returns
        -------
        list of tuple
            Distinct ``(operation_id, operation_version, descriptor_sha256)``, sorted.
        """
        self._require_active()
        rows = await _fetchall(
            self._conn,
            "SELECT DISTINCT operation_id, operation_version, descriptor_sha256 FROM operations"
            " WHERE state IN ('queued', 'claimed', 'running') ORDER BY 1, 2, 3",
        )
        return [(row[0], row[1], row[2]) for row in rows]

    async def worker(self) -> WorkerRecord:
        """Return what operators asked of the worker environment."""
        self._require_active()
        row = await _fetchrow(self._conn, "SELECT held_closed, destroy_requested_at FROM worker WHERE singleton=1")
        return WorkerRecord(held_closed=bool(row["held_closed"]), destroy_requested_at=row["destroy_requested_at"])

    async def revision(self) -> int:
        """Return the current queue revision."""
        self._require_active()
        return await self._revision()

    def _require_active(self) -> None:
        # A stale transaction would otherwise write in autocommit mode, outside any revision guarantee.
        if not self._active:
            raise RuntimeError("Transaction used outside its Store.read() or Store.write() call")

    async def _revision(self) -> int:
        return (await _fetchrow(self._conn, "SELECT queue_revision FROM store_metadata WHERE singleton=1"))[0]


class Transaction(ReadTransaction):
    """Queue edits and reads inside one `Store.write` call.

    Each edit checks that the caller holds control, then ``expected_revision``, then its preconditions, then
    writes, bumps the queue revision exactly once and appends events stamped with the new revision.
    """

    def __init__(self, conn: aiosqlite.Connection, now: int):
        super().__init__(conn, now)
        self._inserted_events = False

    async def submit(
        self,
        *,
        principal: str,
        client_id: str,
        expected_revision: int,
        operation_id: str,
        operation_version: str,
        parameters: Mapping[str, Any],
        descriptor_sha256: str,
        position: int | None = None,
    ) -> tuple[OperationRecord, int]:
        """Add a new operation to the queue, at its end or at ``position``.

        Parameters
        ----------
        principal : str
            Principal making the edit.
        client_id : str
            Client application the principal acts through.
        expected_revision : int
            Queue revision the edit is based on.
        operation_id : str
            Identifier of the operation type.
        operation_version : str
            Version of the operation descriptor.
        parameters : mapping
            JSON-serializable operation parameters.
        descriptor_sha256 : str
            Hash of the operation descriptor.
        position : int or None, optional
            Queue index to insert at, 0 for the front; None appends.

        Returns
        -------
        record : OperationRecord
            The new operation.
        revision : int
            The new queue revision.

        Raises
        ------
        ControlRequired
            ``principal`` does not hold control.
        StaleRevision
            ``expected_revision`` is not the current revision.
        InvalidPosition
            ``position`` is beyond the end of the queue.
        """
        operation = OperationSpec(operation_id, operation_version, dict(parameters), descriptor_sha256)
        (record,), revision = await self.submit_many(
            principal=principal,
            client_id=client_id,
            expected_revision=expected_revision,
            operations=[operation],
            position=position,
        )
        return record, revision

    async def submit_many(
        self,
        *,
        principal: str,
        client_id: str,
        expected_revision: int,
        operations: Sequence[OperationSpec],
        position: int | None = None,
    ) -> tuple[list[OperationRecord], int]:
        """Add new operations to the queue in one edit, in order, at its end or from ``position`` on.

        Parameters
        ----------
        principal : str
            Principal making the edit.
        client_id : str
            Client application the principal acts through.
        expected_revision : int
            Queue revision the edit is based on.
        operations : sequence of OperationSpec
            Operations validated against the catalog, in the order they should run.
        position : int or None, optional
            Queue index the first operation is inserted at, 0 for the front; None appends.

        Returns
        -------
        records : list of OperationRecord
            The new operations, in order.
        revision : int
            The new queue revision.

        Raises
        ------
        ControlRequired
            ``principal`` does not hold control.
        StaleRevision
            ``expected_revision`` is not the current revision.
        InvalidPosition
            ``position`` is beyond the end of the queue.
        """
        self._require_active()
        await self._require_control(principal)
        await self._check_revision(expected_revision)
        records = [
            await self._insert_operation(
                principal,
                client_id,
                operation.operation_id,
                operation.operation_version,
                operation.parameters,
                operation.descriptor_sha256,
            )
            for operation in operations
        ]
        await self._place([record.operation_uid for record in records], position)
        revision = await self._bump_revision()
        queue_execution_uid = await self._running_execution_uid()
        for index, record in enumerate(records):
            payload = _submitted_payload(record)
            if position is not None:
                payload["position"] = position + index
            await self._append_event(
                ActorKind.PRINCIPAL,
                principal,
                EventType.OPERATION_SUBMITTED,
                revision,
                payload,
                client_id=client_id,
                operation_uid=record.operation_uid,
                queue_execution_uid=queue_execution_uid,
            )
        return records, revision

    async def replace(
        self,
        *,
        principal: str,
        client_id: str,
        expected_revision: int,
        operation_uid: str,
        operation_id: str,
        operation_version: str,
        parameters: Mapping[str, Any],
        descriptor_sha256: str,
    ) -> tuple[OperationRecord, int]:
        """Replace a queued operation by a new one at the same queue position.

        The old operation becomes ``replaced`` and links to its replacement.

        Parameters
        ----------
        principal : str
            Principal making the edit.
        client_id : str
            Client application the principal acts through.
        expected_revision : int
            Queue revision the edit is based on.
        operation_uid : str
            Queued operation to replace.
        operation_id, operation_version, parameters, descriptor_sha256
            The replacement, as for `submit`.

        Returns
        -------
        record : OperationRecord
            The replacement.
        revision : int
            The new queue revision.

        Raises
        ------
        ControlRequired
            ``principal`` does not hold control.
        StaleRevision
            ``expected_revision`` is not the current revision.
        OperationNotFound
            ``operation_uid`` does not exist.
        OperationNotPending
            ``operation_uid`` is not queued.
        """
        self._require_active()
        await self._require_control(principal)
        await self._check_revision(expected_revision)
        old = await self._pending_operation(operation_uid)
        # A queued operation always has a queue entry.
        entry = await _fetchrow(
            self._conn, "SELECT position FROM queue_entries WHERE operation_uid=?", (operation_uid,)
        )
        position = entry["position"]
        # Insert before update: replaced_by references the replacement row.
        record = await self._insert_operation(
            principal, client_id, operation_id, operation_version, parameters, descriptor_sha256
        )
        await self._conn.execute("DELETE FROM queue_entries WHERE operation_uid=?", (operation_uid,))
        await self._conn.execute(
            "INSERT INTO queue_entries(operation_uid, position) VALUES (?, ?)", (record.operation_uid, position)
        )
        await self._conn.execute(
            "UPDATE operations SET state=?, replaced_by=?, updated_at=? WHERE operation_uid=?",
            (OperationState.REPLACED.value, record.operation_uid, max(self._now, old.submitted_at), operation_uid),
        )
        revision = await self._bump_revision()
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.OPERATION_REPLACED,
            revision,
            {"replaced_by": record.operation_uid},
            client_id=client_id,
            operation_uid=operation_uid,
        )
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.OPERATION_SUBMITTED,
            revision,
            {**_submitted_payload(record), "replaces": operation_uid},
            client_id=client_id,
            operation_uid=record.operation_uid,
            queue_execution_uid=await self._running_execution_uid(),
        )
        return record, revision

    async def cancel(
        self, *, principal: str, client_id: str, expected_revision: int, operation_uid: str
    ) -> tuple[OperationRecord, int]:
        """Remove a queued operation from the queue and mark it cancelled.

        Parameters
        ----------
        principal : str
            Principal making the edit.
        client_id : str
            Client application the principal acts through.
        expected_revision : int
            Queue revision the edit is based on.
        operation_uid : str
            Queued operation to cancel.

        Returns
        -------
        record : OperationRecord
            The cancelled operation.
        revision : int
            The new queue revision.

        Raises
        ------
        ControlRequired
            ``principal`` does not hold control.
        StaleRevision
            ``expected_revision`` is not the current revision.
        OperationNotFound
            ``operation_uid`` does not exist.
        OperationNotPending
            ``operation_uid`` is not queued.
        """
        (record,), revision = await self.cancel_many(
            principal=principal,
            client_id=client_id,
            expected_revision=expected_revision,
            operation_uids=[operation_uid],
        )
        return record, revision

    async def cancel_many(
        self, *, principal: str, client_id: str, expected_revision: int, operation_uids: Sequence[str]
    ) -> tuple[list[OperationRecord], int]:
        """Remove queued operations from the queue in one edit and mark them cancelled; all or none.

        Parameters
        ----------
        principal : str
            Principal making the edit.
        client_id : str
            Client application the principal acts through.
        expected_revision : int
            Queue revision the edit is based on.
        operation_uids : sequence of str
            Queued operations to cancel, each once.

        Returns
        -------
        records : list of OperationRecord
            The cancelled operations, in the order named.
        revision : int
            The new queue revision.

        Raises
        ------
        ControlRequired
            ``principal`` does not hold control.
        StaleRevision
            ``expected_revision`` is not the current revision.
        OperationNotFound
            An operation does not exist.
        OperationNotPending
            An operation is not queued, or is named twice.
        """
        self._require_active()
        await self._require_control(principal)
        await self._check_revision(expected_revision)
        revision = await self._cancel_queued(principal, client_id, operation_uids)
        return [await self.operation(uid) for uid in operation_uids], revision

    async def clear_queue(self, *, principal: str, client_id: str, expected_revision: int) -> QueueSnapshot:
        """Cancel every queued operation in one edit; with nothing queued, change nothing.

        Parameters
        ----------
        principal : str
            Principal making the edit.
        client_id : str
            Client application the principal acts through.
        expected_revision : int
            Queue revision the edit is based on.

        Returns
        -------
        QueueSnapshot
            The empty queue, at the new revision; at the current one if nothing was queued.

        Raises
        ------
        ControlRequired
            ``principal`` does not hold control.
        StaleRevision
            ``expected_revision`` is not the current revision.
        """
        self._require_active()
        await self._require_control(principal)
        await self._check_revision(expected_revision)
        queued = await self._queued_uids()
        if queued:
            await self._cancel_queued(principal, client_id, queued)
        return await self.queue()

    async def reorder(
        self, *, principal: str, client_id: str, expected_revision: int, operation_uids: Sequence[str]
    ) -> QueueSnapshot:
        """Reorder the queue; an unchanged order still counts as an edit.

        Parameters
        ----------
        principal : str
            Principal making the edit.
        client_id : str
            Client application the principal acts through.
        expected_revision : int
            Queue revision the edit is based on.
        operation_uids : sequence of str
            Every queued operation exactly once, in the new order.

        Returns
        -------
        QueueSnapshot
            The reordered queue at the new revision.

        Raises
        ------
        ControlRequired
            ``principal`` does not hold control.
        StaleRevision
            ``expected_revision`` is not the current revision.
        InvalidReorder
            ``operation_uids`` omits, repeats or adds an operation.
        """
        self._require_active()
        await self._require_control(principal)
        await self._check_revision(expected_revision)
        current = await self._queued_uids()
        if len(operation_uids) != len(current) or set(operation_uids) != set(current):
            raise InvalidReorder()
        await self._conn.execute("DELETE FROM queue_entries")
        await self._conn.executemany(
            "INSERT INTO queue_entries(operation_uid, position) VALUES (?, ?)",
            [(uid, index) for index, uid in enumerate(operation_uids)],
        )
        revision = await self._bump_revision()
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.QUEUE_REORDERED,
            revision,
            {"operation_uids": list(operation_uids)},
            client_id=client_id,
        )
        return await self.queue()

    async def claim_control(self, *, principal: str, client_id: str) -> tuple[ControlRecord, bool]:
        """Take control if nobody holds it.

        Parameters
        ----------
        principal : str
            Principal claiming control; control is its own, whichever client acts as it.
        client_id : str
            Client application the principal acts through; recorded in the event only.

        Returns
        -------
        record : ControlRecord
            The grant ``principal`` holds.
        claimed : bool
            True if this call granted it; False if ``principal`` already held it and nothing was written.

        Raises
        ------
        ControlHeld
            Another principal holds control.
        """
        self._require_active()
        current = await self.control()
        if current is not None:
            if current.holder != principal:
                raise ControlHeld(current.holder, current.acquired_at)
            return current, False
        record = await self._grant_control(principal)
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.CONTROL_CLAIMED,
            await self._revision(),
            {"control_uid": record.control_uid},
            client_id=client_id,
        )
        return record, True

    async def release_control(self, *, principal: str, client_id: str, control_uid: str | None = None) -> None:
        """Give up the caller's control, for every client acting as it.

        Parameters
        ----------
        principal : str
            Principal holding control.
        client_id : str
            Client application the principal acts through; recorded in the event only.
        control_uid : str, optional
            Release only this grant, so a client ends only control it claimed: if ``principal`` holds another
            grant, e.g. one it took back after someone else took control, nothing is released.

        Raises
        ------
        ControlRequired
            ``principal`` does not hold control, or holds another grant than ``control_uid``.
        """
        self._require_active()
        control = await self._require_control(principal)
        if control_uid is not None and control.control_uid != control_uid:
            raise ControlRequired(principal, control_uid)
        await self._conn.execute("DELETE FROM control")
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.CONTROL_RELEASED,
            await self._revision(),
            {"control_uid": control.control_uid},
            client_id=client_id,
        )

    async def take_control(self, *, principal: str, client_id: str, note: str) -> ControlRecord:
        """Take control, from its holder if anyone holds it.

        Whether ``principal`` may take control is for the caller to decide. Taking control ``principal`` already
        holds changes nothing.

        Parameters
        ----------
        principal : str
            Principal taking control.
        client_id : str
            Client application the principal acts through; recorded in the event only.
        note : str
            Why control is taken, recorded in the event.

        Returns
        -------
        ControlRecord
            The grant ``principal`` holds.

        Raises
        ------
        ValueError
            ``note`` is blank.
        """
        self._require_active()
        if not note.strip():
            raise ValueError("note must not be blank")
        previous = await self.control()
        if previous is not None and previous.holder == principal:
            return previous
        record = await self._grant_control(principal)
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.CONTROL_TAKEN,
            await self._revision(),
            {
                "control_uid": record.control_uid,
                "previous_holder": None if previous is None else previous.holder,
                "note": note,
            },
            client_id=client_id,
        )
        return record

    async def suspend(
        self, *, principal: str, client_id: str, kind: SuspensionKind, subject: str, note: str
    ) -> SuspensionRecord:
        """Refuse every request of an identity or through a client application until the suspension is lifted.

        Whether ``principal`` may suspend is for the caller to decide. Control and pending proposals stay as they
        are.

        Parameters
        ----------
        principal : str
            Principal suspending.
        client_id : str
            Client application the principal acts through.
        kind : SuspensionKind
            Whether ``subject`` is an identity or a client application.
        subject : str
            The principal or client application to suspend.
        note : str
            Why; recorded in the suspension and its event.

        Returns
        -------
        SuspensionRecord

        Raises
        ------
        ValueError
            ``note`` is blank.
        SelfSuspension
            ``subject`` is ``principal`` itself, or the client it acts through.
        AlreadySuspended
            ``subject`` is already suspended.
        """
        self._require_active()
        if not note.strip():
            raise ValueError("suspension note must not be blank")
        if (kind, subject) in ((SuspensionKind.PRINCIPAL, principal), (SuspensionKind.CLIENT, client_id)):
            # Suspending oneself would lock out the only administrator who could lift it.
            raise SelfSuspension()
        existing = await _fetchone(
            self._conn, "SELECT 1 FROM suspensions WHERE kind=? AND subject=?", (kind.value, subject)
        )
        if existing is not None:
            raise AlreadySuspended(kind, subject)
        record = SuspensionRecord(kind, subject, note, principal, client_id, self._now)
        await self._conn.execute(
            "INSERT INTO suspensions(kind, subject, note, suspended_by, suspended_via, suspended_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (kind.value, subject, note, principal, client_id, self._now),
        )
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.ACCESS_SUSPENDED,
            await self._revision(),
            {"kind": kind.value, "subject": subject, "note": note},
            client_id=client_id,
        )
        return record

    async def lift_suspension(self, *, principal: str, client_id: str, kind: SuspensionKind, subject: str) -> None:
        """Accept requests of a suspended identity or client application again.

        Parameters
        ----------
        principal : str
            Principal lifting the suspension.
        client_id : str
            Client application the principal acts through.
        kind : SuspensionKind
            Whether ``subject`` is an identity or a client application.
        subject : str
            The suspended principal or client application.

        Raises
        ------
        SuspensionNotFound
            ``subject`` is not suspended.
        """
        self._require_active()
        cursor = await self._conn.execute(
            "DELETE FROM suspensions WHERE kind=? AND subject=?", (kind.value, subject)
        )
        if cursor.rowcount == 0:
            raise SuspensionNotFound(kind, subject)
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.ACCESS_RESTORED,
            await self._revision(),
            {"kind": kind.value, "subject": subject},
            client_id=client_id,
        )

    async def propose(
        self, *, principal: str, client_id: str, note: str, operations: Sequence[OperationSpec]
    ) -> ProposalRecord:
        """Propose operations for the queue; they run only once an operator approves the proposal.

        Needs no control and leaves the queue as it is.

        Parameters
        ----------
        principal : str
            Principal proposing.
        client_id : str
            Client application the principal acts through.
        note : str
            Why the work is proposed.
        operations : sequence of OperationSpec
            Operations validated against the catalog, in the order they should run.

        Returns
        -------
        ProposalRecord
            The new proposal, ``pending`` at version 1.
        """
        self._require_active()
        proposal_uid = str(uuid.uuid4())
        proposed = [dataclasses.asdict(operation) for operation in operations]
        await self._conn.execute(
            "INSERT INTO proposals(proposal_uid, version, state, note, operations_json, proposed_by, proposed_via,"
            " created_at, updated_at) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?)",
            (
                proposal_uid,
                ProposalState.PENDING.value,
                note,
                _dumps(proposed),
                principal,
                client_id,
                self._now,
                self._now,
            ),
        )
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.PROPOSAL_SUBMITTED,
            await self._revision(),
            {"version": 1, "note": note, "operations": proposed},
            client_id=client_id,
            proposal_uid=proposal_uid,
        )
        return await self.proposal(proposal_uid)

    async def revise_proposal(
        self,
        *,
        principal: str,
        client_id: str,
        proposal_uid: str,
        version: int,
        note: str,
        operations: Sequence[OperationSpec],
    ) -> ProposalRecord:
        """Replace the note and operations of the caller's pending proposal, as its next version.

        Parameters
        ----------
        principal : str
            Principal that made the proposal.
        client_id : str
            Client application the principal acts through; becomes the proposal's ``proposed_via``.
        proposal_uid : str
            Pending proposal to revise.
        version : int
            The version the revision is based on.
        note, operations
            The new version, as for `propose`.

        Returns
        -------
        ProposalRecord
            The proposal at its new version.

        Raises
        ------
        ProposalNotFound
            ``proposal_uid`` does not exist.
        NotProposer
            ``principal`` did not make the proposal.
        ProposalNotPending
            The proposal is no longer pending.
        StaleProposal
            ``version`` is not the proposal's current version.
        """
        self._require_active()
        record = await self._pending_proposal(proposal_uid, version, proposer=principal)
        new_version = record.version + 1
        proposed = [dataclasses.asdict(operation) for operation in operations]
        await self._conn.execute(
            "UPDATE proposals SET version=?, note=?, operations_json=?, proposed_via=?,"
            " updated_at=MAX(?, created_at) WHERE proposal_uid=?",
            (new_version, note, _dumps(proposed), client_id, self._now, proposal_uid),
        )
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.PROPOSAL_REVISED,
            await self._revision(),
            {"version": new_version, "note": note, "operations": proposed},
            client_id=client_id,
            proposal_uid=proposal_uid,
        )
        return await self.proposal(proposal_uid)

    async def withdraw_proposal(
        self, *, principal: str, client_id: str, proposal_uid: str, version: int
    ) -> ProposalRecord:
        """Withdraw the caller's pending proposal; it will not run.

        Parameters
        ----------
        principal : str
            Principal that made the proposal.
        client_id : str
            Client application the principal acts through.
        proposal_uid : str
            Pending proposal to withdraw.
        version : int
            The version the withdrawal is based on.

        Returns
        -------
        ProposalRecord
            The proposal, now ``withdrawn``.

        Raises
        ------
        ProposalNotFound, NotProposer, ProposalNotPending, StaleProposal
            As for `revise_proposal`.
        """
        self._require_active()
        record = await self._pending_proposal(proposal_uid, version, proposer=principal)
        await self._conn.execute(
            "UPDATE proposals SET state=?, updated_at=MAX(?, created_at) WHERE proposal_uid=?",
            (ProposalState.WITHDRAWN.value, self._now, proposal_uid),
        )
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.PROPOSAL_WITHDRAWN,
            await self._revision(),
            {"version": record.version},
            client_id=client_id,
            proposal_uid=proposal_uid,
        )
        return await self.proposal(proposal_uid)

    async def reject_proposal(
        self, *, principal: str, client_id: str, proposal_uid: str, version: int, note: str
    ) -> ProposalRecord:
        """Refuse a pending proposal, with a note saying why; it will not run.

        Parameters
        ----------
        principal : str
            Principal rejecting; must hold control.
        client_id : str
            Client application the principal acts through.
        proposal_uid : str
            Pending proposal to reject.
        version : int
            The version the decision is based on.
        note : str
            Why it is rejected; recorded in the proposal and its event.

        Returns
        -------
        ProposalRecord
            The proposal, now ``rejected``.

        Raises
        ------
        ValueError
            ``note`` is blank.
        ControlRequired
            ``principal`` does not hold control.
        ProposalNotFound
            ``proposal_uid`` does not exist.
        ProposalNotPending
            The proposal is no longer pending.
        StaleProposal
            ``version`` is not the proposal's current version.
        """
        self._require_active()
        if not note.strip():
            raise ValueError("rejection note must not be blank")
        await self._require_control(principal)
        record = await self._pending_proposal(proposal_uid, version)
        await self._conn.execute(
            "UPDATE proposals SET state=?, decided_by=?, decided_via=?, decision_note=?,"
            " updated_at=MAX(?, created_at) WHERE proposal_uid=?",
            (ProposalState.REJECTED.value, principal, client_id, note, self._now, proposal_uid),
        )
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.PROPOSAL_REJECTED,
            await self._revision(),
            {"version": record.version, "note": note},
            client_id=client_id,
            proposal_uid=proposal_uid,
        )
        return await self.proposal(proposal_uid)

    async def approve_proposal(
        self,
        *,
        principal: str,
        client_id: str,
        expected_revision: int,
        proposal_uid: str,
        version: int,
        validate: Callable[[Sequence[OperationSpec]], Sequence[str]],
    ) -> tuple[ProposalRecord, int]:
        """Approve a pending proposal: append its operations to the end of the queue, in order.

        The operations are submitted by ``principal``, through ``client_id``, and link back to the proposal. Like
        any queue edit, the approval bumps the queue revision once; operations approved while a queue execution
        is running run in it.

        Parameters
        ----------
        principal : str
            Principal approving; must hold control.
        client_id : str
            Client application the principal acts through.
        expected_revision : int
            Queue revision the approval is based on.
        proposal_uid : str
            Pending proposal to approve.
        version : int
            The version the decision is based on.
        validate : callable
            Validates the proposal's operations against the current catalog and returns the descriptor hash of
            each, in order, or raises. Called after every other check, so a refusal writes nothing.

        Returns
        -------
        record : ProposalRecord
            The proposal, now ``approved``.
        revision : int
            The new queue revision.

        Raises
        ------
        ControlRequired
            ``principal`` does not hold control.
        StaleRevision
            ``expected_revision`` is not the current revision.
        ProposalNotFound
            ``proposal_uid`` does not exist.
        ProposalNotPending
            The proposal is no longer pending.
        StaleProposal
            ``version`` is not the proposal's current version.
        Exception
            Whatever ``validate`` raises.
        """
        self._require_active()
        await self._require_control(principal)
        await self._check_revision(expected_revision)
        record = await self._pending_proposal(proposal_uid, version)
        descriptor_sha256s = validate(record.operations)
        operations: list[OperationRecord] = []
        for proposed, descriptor_sha256 in zip(record.operations, descriptor_sha256s, strict=True):
            operation = await self._insert_operation(
                principal,
                client_id,
                proposed.operation_id,
                proposed.operation_version,
                proposed.parameters,
                descriptor_sha256,
                proposal_uid=proposal_uid,
            )
            operations.append(operation)
        operation_uids = [operation.operation_uid for operation in operations]
        await self._place(operation_uids, None)
        await self._conn.execute(
            "UPDATE proposals SET state=?, decided_by=?, decided_via=?, operation_uids_json=?,"
            " updated_at=MAX(?, created_at) WHERE proposal_uid=?",
            (ProposalState.APPROVED.value, principal, client_id, _dumps(operation_uids), self._now, proposal_uid),
        )
        revision = await self._bump_revision()
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.PROPOSAL_APPROVED,
            revision,
            {"version": record.version, "operation_uids": operation_uids},
            client_id=client_id,
            proposal_uid=proposal_uid,
        )
        queue_execution_uid = await self._running_execution_uid()
        for operation in operations:
            await self._append_event(
                ActorKind.PRINCIPAL,
                principal,
                EventType.OPERATION_SUBMITTED,
                revision,
                {**_submitted_payload(operation), "proposal_uid": proposal_uid},
                client_id=client_id,
                operation_uid=operation.operation_uid,
                queue_execution_uid=queue_execution_uid,
                proposal_uid=proposal_uid,
            )
        return await self.proposal(proposal_uid), revision

    async def start_queue_execution(
        self,
        *,
        principal: str,
        client_id: str,
        expected_revision: int,
        policy: FailurePolicy = FailurePolicy.STOP_ON_FAILURE,
        keep_open: bool = False,
    ) -> tuple[QueueExecutionRecord, int]:
        """Start running the queue.

        The queued operations, and any submitted while the execution is running, are admitted to it:
        `claim_next` hands them to the scheduler one at a time, in queue order, whether or not anyone
        still holds control.

        Parameters
        ----------
        principal : str
            Principal starting the execution.
        client_id : str
            Client application the principal acts through.
        expected_revision : int
            Queue revision the start is based on, so that the queue admitted is the queue the client saw.
        policy : FailurePolicy, optional
            What a failed operation does to the execution.
        keep_open : bool, optional
            Keep running when the queue empties, running operations submitted later, until stopped; the queue may
            then be empty at the start.

        Returns
        -------
        record : QueueExecutionRecord
            The new execution.
        revision : int
            The new queue revision.

        Raises
        ------
        ControlRequired
            ``principal`` does not hold control.
        StaleRevision
            ``expected_revision`` is not the current revision.
        ExecutionActive
            Another execution is running or stopping.
        DispatchBlocked
            An execution is blocked until recovery is acknowledged.
        QueueEmpty
            No operation is queued and ``keep_open`` is false.
        WorkerHeldClosed
            The worker environment is held closed.
        """
        self._require_active()
        await self._require_control(principal)
        await self._check_revision(expected_revision)
        blocked = await self.blocked_execution()
        if blocked is not None:
            raise DispatchBlocked(blocked.queue_execution_uid)
        active = await self.active_execution()
        if active is not None:
            raise ExecutionActive(active.queue_execution_uid)
        if (await self.worker()).held_closed:
            raise WorkerHeldClosed()
        queued = await self._queued_uids()
        if not queued and not keep_open:
            raise QueueEmpty()
        queue_execution_uid = str(uuid.uuid4())
        await self._conn.execute(
            "INSERT INTO queue_executions(queue_execution_uid, state, policy, started_by, started_via, started_at,"
            " updated_at, keep_open) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                queue_execution_uid,
                QueueExecutionState.RUNNING.value,
                policy.value,
                principal,
                client_id,
                self._now,
                self._now,
                int(keep_open),
            ),
        )
        revision = await self._bump_revision()
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.QUEUE_EXECUTION_STARTED,
            revision,
            {"policy": policy.value, "operation_uids": queued, "keep_open": keep_open},
            client_id=client_id,
            queue_execution_uid=queue_execution_uid,
        )
        return await self.queue_execution(queue_execution_uid), revision

    async def stop_queue_execution(
        self, *, principal: str, client_id: str, expected_revision: int, queue_execution_uid: str
    ) -> tuple[QueueExecutionRecord, int]:
        """Stop a running queue execution once its current operation finishes.

        With no operation claimed or running, the execution stops at once. Needs no control: a stop only
        reduces what runs.

        Parameters
        ----------
        principal : str
            Principal stopping the execution.
        client_id : str
            Client application the principal acts through.
        expected_revision : int
            Queue revision the stop is based on.
        queue_execution_uid : str
            Running execution to stop.

        Returns
        -------
        record : QueueExecutionRecord
            The execution, ``stopping`` or already ``stopped``.
        revision : int
            The new queue revision.

        Raises
        ------
        StaleRevision
            ``expected_revision`` is not the current revision.
        ExecutionNotFound
            ``queue_execution_uid`` does not exist.
        ExecutionNotRunning
            ``queue_execution_uid`` is not running.
        """
        self._require_active()
        await self._check_revision(expected_revision)
        execution = await self.queue_execution(queue_execution_uid)
        if execution.state is not QueueExecutionState.RUNNING:
            raise ExecutionNotRunning(queue_execution_uid, execution.state)
        await self._conn.execute(
            "UPDATE queue_executions SET state=?, updated_at=? WHERE queue_execution_uid=?",
            (QueueExecutionState.STOPPING.value, self._now, queue_execution_uid),
        )
        revision = await self._bump_revision()
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.QUEUE_EXECUTION_STOP_REQUESTED,
            revision,
            {},
            client_id=client_id,
            queue_execution_uid=queue_execution_uid,
        )
        await self._end_execution_if_done(ActorKind.PRINCIPAL, principal, revision, client_id=client_id)
        return await self.queue_execution(queue_execution_uid), revision

    async def cancel_stop_queue_execution(
        self, *, principal: str, client_id: str, expected_revision: int, queue_execution_uid: str
    ) -> tuple[QueueExecutionRecord, int]:
        """Cancel a pending stop of a queue execution; it runs on.

        Needs control, as starting does: it lets more work run. A stop, abort or halt requested on the live
        attempt still stops the execution when that attempt ends.

        Parameters
        ----------
        principal : str
            Principal cancelling the stop.
        client_id : str
            Client application the principal acts through.
        expected_revision : int
            Queue revision the cancellation is based on.
        queue_execution_uid : str
            Stopping execution.

        Returns
        -------
        record : QueueExecutionRecord
            The execution, ``running`` again.
        revision : int
            The new queue revision.

        Raises
        ------
        ControlRequired
            ``principal`` does not hold control.
        StaleRevision
            ``expected_revision`` is not the current revision.
        ExecutionNotFound
            ``queue_execution_uid`` does not exist.
        ExecutionNotStopping
            ``queue_execution_uid`` is not stopping.
        """
        self._require_active()
        await self._require_control(principal)
        await self._check_revision(expected_revision)
        execution = await self.queue_execution(queue_execution_uid)
        if execution.state is not QueueExecutionState.STOPPING:
            raise ExecutionNotStopping(queue_execution_uid, execution.state)
        await self._conn.execute(
            "UPDATE queue_executions SET state=?, updated_at=? WHERE queue_execution_uid=?",
            (QueueExecutionState.RUNNING.value, self._now, queue_execution_uid),
        )
        revision = await self._bump_revision()
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.QUEUE_EXECUTION_STOP_CANCELLED,
            revision,
            {},
            client_id=client_id,
            queue_execution_uid=queue_execution_uid,
        )
        return await self.queue_execution(queue_execution_uid), revision

    async def claim_next(self) -> tuple[AttemptRecord, OperationRecord, int] | None:
        """Take the operation at the head of the queue for the running execution to execute.

        Needs no control: the execution authorizes the scheduler. At most one attempt is claimed or
        running at a time.

        Returns
        -------
        attempt : AttemptRecord
            The new attempt.
        record : OperationRecord
            The claimed operation.
        revision : int
            The new queue revision.

        None if no execution is running, an attempt is still claimed or running, or the queue is empty.
        """
        self._require_active()
        queue_execution_uid = await self._running_execution_uid()
        if queue_execution_uid is None or await self._has_live_attempt():
            return None
        head = await _fetchone(self._conn, "SELECT operation_uid FROM queue_entries ORDER BY position LIMIT 1")
        if head is None:
            return None
        operation_uid = head["operation_uid"]
        attempt_uid = str(uuid.uuid4())
        await self._conn.execute("DELETE FROM queue_entries WHERE operation_uid=?", (operation_uid,))
        await self._set_operation_state(operation_uid, OperationState.CLAIMED)
        await self._conn.execute(
            "INSERT INTO attempts(attempt_uid, operation_uid, queue_execution_uid, state, claimed_at, updated_at,"
            " item_uid, diagnostic) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)",
            (attempt_uid, operation_uid, queue_execution_uid, AttemptState.CLAIMED.value, self._now, self._now),
        )
        revision = await self._bump_revision()
        await self._append_event(
            ActorKind.SCHEDULER,
            queue_execution_uid,
            EventType.OPERATION_CLAIMED,
            revision,
            {},
            operation_uid=operation_uid,
            queue_execution_uid=queue_execution_uid,
            attempt_uid=attempt_uid,
        )
        return await self.attempt(attempt_uid), await self.operation(operation_uid), revision

    async def mark_attempt_running(self, *, attempt_uid: str, item_uid: str) -> tuple[AttemptRecord, int]:
        """Record that a claimed attempt started running on the worker.

        Parameters
        ----------
        attempt_uid : str
            Claimed attempt.
        item_uid : str
            The manager's identifier for the running item.

        Returns
        -------
        attempt : AttemptRecord
            The running attempt.
        revision : int
            The new queue revision.

        Raises
        ------
        AttemptNotFound
            ``attempt_uid`` does not exist.
        InvalidAttemptTransition
            ``attempt_uid`` is not claimed.
        """
        self._require_active()
        attempt = await self.attempt(attempt_uid)
        if attempt.state is not AttemptState.CLAIMED:
            raise InvalidAttemptTransition(attempt_uid, attempt.state, AttemptState.RUNNING)
        await self._conn.execute(
            "UPDATE attempts SET state=?, item_uid=?, updated_at=? WHERE attempt_uid=?",
            (AttemptState.RUNNING.value, item_uid, self._now, attempt_uid),
        )
        await self._set_operation_state(attempt.operation_uid, OperationState.RUNNING)
        revision = await self._bump_revision()
        await self._append_event(
            ActorKind.SCHEDULER,
            attempt.queue_execution_uid,
            EventType.OPERATION_RUNNING,
            revision,
            {"item_uid": item_uid},
            operation_uid=attempt.operation_uid,
            queue_execution_uid=attempt.queue_execution_uid,
            attempt_uid=attempt_uid,
        )
        return await self.attempt(attempt_uid), revision

    async def finish_attempt(
        self,
        *,
        attempt_uid: str,
        state: AttemptState,
        diagnostic: str | None = None,
        traceback: str | None = None,
        run_uids: Sequence[str] = (),
    ) -> tuple[AttemptRecord, int]:
        """Record how a claimed or running attempt ended, and end or block its execution accordingly.

        The execution stops after an aborted attempt, after an attempt a principal asked to stop, abort or halt
        whatever its outcome, and after a failed one under `FailurePolicy.STOP_ON_FAILURE`; unless kept open, it
        completes when nothing is left to claim. An ``unknown`` outcome blocks the execution under either policy,
        until `acknowledge_recovery`.

        Parameters
        ----------
        attempt_uid : str
            Claimed or running attempt.
        state : AttemptState
            ``succeeded``, ``failed``, ``aborted`` or ``unknown``; the operation ends in the same state.
        diagnostic : str or None, optional
            Why it ended as it did.
        traceback : str or None, optional
            Python traceback of the failure, as the worker reported it.
        run_uids : sequence of str, optional
            Bluesky runs the attempt produced; recorded in the event.

        Returns
        -------
        attempt : AttemptRecord
            The finished attempt.
        revision : int
            The new queue revision.

        Raises
        ------
        ValueError
            ``state`` is not terminal.
        AttemptNotFound
            ``attempt_uid`` does not exist.
        InvalidAttemptTransition
            ``attempt_uid`` has already finished.
        """
        self._require_active()
        event_type = _TERMINAL_ATTEMPT_EVENTS.get(state)
        if event_type is None:
            raise ValueError(f"{state.value} is not a terminal attempt state")
        attempt = await self.attempt(attempt_uid)
        if attempt.state not in (AttemptState.CLAIMED, AttemptState.RUNNING):
            raise InvalidAttemptTransition(attempt_uid, attempt.state, state)
        await self._conn.execute(
            "UPDATE attempts SET state=?, diagnostic=?, traceback=?, updated_at=? WHERE attempt_uid=?",
            (state.value, diagnostic, traceback, self._now, attempt_uid),
        )
        await self._set_operation_state(attempt.operation_uid, OperationState(state.value))
        revision = await self._bump_revision()
        await self._append_event(
            ActorKind.SCHEDULER,
            attempt.queue_execution_uid,
            event_type,
            revision,
            {"diagnostic": diagnostic, "run_uids": list(run_uids)},
            operation_uid=attempt.operation_uid,
            queue_execution_uid=attempt.queue_execution_uid,
            attempt_uid=attempt_uid,
        )
        if state is AttemptState.UNKNOWN:
            await self._block_execution(attempt, revision)
        else:
            execution = await self.queue_execution(attempt.queue_execution_uid)
            # A stop, abort or halt asked for ends the execution even if the attempt finished first, or failed
            # because it could not pause, so that nothing else starts once someone has asked to end it. A pause
            # alone does not.
            stop = (
                state is AttemptState.ABORTED
                or attempt.end_requested is not None
                or (state is AttemptState.FAILED and execution.policy is FailurePolicy.STOP_ON_FAILURE)
            )
            await self._end_execution_if_done(
                ActorKind.SCHEDULER, attempt.queue_execution_uid, revision, stop=stop
            )
        return await self.attempt(attempt_uid), revision

    async def resolve_unknown_attempt(
        self,
        *,
        attempt_uid: str,
        state: AttemptState,
        item_uid: str | None,
        diagnostic: str | None = None,
        traceback: str | None = None,
        run_uids: Sequence[str] = (),
    ) -> tuple[AttemptRecord, int]:
        """Record the outcome the manager later proved for an ``unknown`` attempt.

        The execution stays blocked: a block clears only by `acknowledge_recovery`.

        Parameters
        ----------
        attempt_uid : str
            Unknown attempt.
        state : AttemptState
            ``succeeded``, ``failed`` or ``aborted``; the operation ends in the same state.
        item_uid : str or None
            The manager's identifier for the item; recorded if the attempt has none yet.
        diagnostic : str or None, optional
            Why it ended as it did.
        traceback : str or None, optional
            Python traceback of the failure, as the worker reported it.
        run_uids : sequence of str, optional
            Bluesky runs the attempt produced; recorded in the event.

        Returns
        -------
        attempt : AttemptRecord
            The attempt with its proven outcome.
        revision : int
            The new queue revision.

        Raises
        ------
        ValueError
            ``state`` is not a proven outcome.
        AttemptNotFound
            ``attempt_uid`` does not exist.
        InvalidAttemptTransition
            ``attempt_uid`` is not unknown.
        """
        self._require_active()
        if state not in _PROVEN_OUTCOMES:
            raise ValueError(f"{state.value} is not a proven outcome")
        attempt = await self.attempt(attempt_uid)
        if attempt.state is not AttemptState.UNKNOWN:
            raise InvalidAttemptTransition(attempt_uid, attempt.state, state)
        await self._conn.execute(
            "UPDATE attempts SET state=?, diagnostic=?, traceback=?, item_uid=COALESCE(item_uid, ?),"
            " updated_at=? WHERE attempt_uid=?",
            (state.value, diagnostic, traceback, item_uid, self._now, attempt_uid),
        )
        await self._set_operation_state(attempt.operation_uid, OperationState(state.value))
        revision = await self._bump_revision()
        await self._append_event(
            ActorKind.SCHEDULER,
            attempt.queue_execution_uid,
            _TERMINAL_ATTEMPT_EVENTS[state],
            revision,
            {"diagnostic": diagnostic, "run_uids": list(run_uids), "previous_state": AttemptState.UNKNOWN.value},
            operation_uid=attempt.operation_uid,
            queue_execution_uid=attempt.queue_execution_uid,
            attempt_uid=attempt_uid,
        )
        return await self.attempt(attempt_uid), revision

    async def request_pause(
        self, *, principal: str, client_id: str, attempt_uid: str, option: PauseOption
    ) -> tuple[AttemptRecord, int]:
        """Ask for a live attempt's plan to pause and stay paused until it is resumed or ended.

        Takes no revision and needs no control. A pause already asked for is escalated to ``immediate``, never
        weakened, and a resume not yet observed is cancelled; otherwise asking again changes nothing. A pause alone
        does not stop the queue execution.

        Parameters
        ----------
        principal : str
            Principal asking.
        client_id : str
            Client application the principal acts through.
        attempt_uid : str
            Claimed or running attempt.
        option : PauseOption
            How soon the plan pauses.

        Returns
        -------
        attempt : AttemptRecord
            The attempt, with ``pause_requested`` set.
        revision : int
            The queue revision after the request; unchanged if nothing changed.

        Raises
        ------
        AttemptNotFound
            ``attempt_uid`` does not exist.
        AttemptNotLive
            ``attempt_uid`` has already ended.
        """
        self._require_active()
        attempt = await self._live_attempt(attempt_uid)
        pause = await self._ask_pause(attempt, option)
        if pause is None:
            return attempt, await self._revision()
        revision = await self._bump_revision()
        await self._attempt_event(
            attempt,
            EventType.OPERATION_PAUSE_REQUESTED,
            revision,
            {"option": pause.value},
            principal=principal,
            client_id=client_id,
        )
        return await self.attempt(attempt_uid), revision

    async def request_resume(
        self, *, principal: str, client_id: str, attempt_uid: str
    ) -> tuple[AttemptRecord, int]:
        """Ask for a paused attempt's plan to continue.

        Needs control, as starting does: it lets work run again. Satisfies the pause asked for; asking again
        before the resume is observed changes nothing.

        Parameters
        ----------
        principal : str
            Principal asking.
        client_id : str
            Client application the principal acts through.
        attempt_uid : str
            Attempt RE Manager was seen paused on.

        Returns
        -------
        attempt : AttemptRecord
            The attempt, with ``resume_requested_at`` set.
        revision : int
            The queue revision after the request; unchanged if nothing changed.

        Raises
        ------
        ControlRequired
            ``principal`` does not hold control.
        AttemptNotFound
            ``attempt_uid`` does not exist.
        AttemptNotLive
            ``attempt_uid`` has already ended.
        AttemptEnding
            A stop, abort or halt of the attempt was asked for.
        AttemptNotPaused
            RE Manager has not been seen paused on the attempt.
        """
        self._require_active()
        await self._require_control(principal)
        attempt = await self._live_attempt(attempt_uid)
        if attempt.end_requested is not None:
            raise AttemptEnding(attempt_uid, attempt.end_requested)
        if attempt.paused_at is None:
            raise AttemptNotPaused(attempt_uid)
        if attempt.resume_requested_at is not None and attempt.pause_requested is None:
            return attempt, await self._revision()
        await self._conn.execute(
            "UPDATE attempts SET resume_requested_at=?, pause_requested=NULL, pause_requested_at=NULL"
            " WHERE attempt_uid=?",
            (self._now, attempt_uid),
        )
        revision = await self._bump_revision()
        await self._attempt_event(
            attempt, EventType.OPERATION_RESUME_REQUESTED, revision, {}, principal=principal, client_id=client_id
        )
        return await self.attempt(attempt_uid), revision

    async def request_end(
        self, *, principal: str, client_id: str, attempt_uid: str, action: EndAction
    ) -> tuple[AttemptRecord, int]:
        """Ask for a paused attempt's plan to end: stop, abort or halt it.

        Takes no revision and needs no control: it only reduces what runs. The queue execution stops once the
        attempt ends, whatever its outcome. The end cannot be changed or undone; asking again for the same one
        changes nothing.

        Parameters
        ----------
        principal : str
            Principal asking.
        client_id : str
            Client application the principal acts through.
        attempt_uid : str
            Attempt RE Manager was seen paused on.
        action : EndAction
            How the plan ends.

        Returns
        -------
        attempt : AttemptRecord
            The attempt, with ``end_requested`` set.
        revision : int
            The queue revision after the request; unchanged if nothing changed.

        Raises
        ------
        AttemptNotFound
            ``attempt_uid`` does not exist.
        AttemptNotLive
            ``attempt_uid`` has already ended.
        AttemptEnding
            Another end of the attempt was asked for.
        AttemptNotPaused
            RE Manager has not been seen paused on the attempt.
        """
        self._require_active()
        attempt = await self._live_attempt(attempt_uid)
        if attempt.end_requested is not None:
            if attempt.end_requested is action:
                return attempt, await self._revision()
            raise AttemptEnding(attempt_uid, attempt.end_requested)
        if attempt.paused_at is None:
            raise AttemptNotPaused(attempt_uid)
        await self._ask_end(attempt, action)
        revision = await self._bump_revision()
        await self._attempt_event(
            attempt,
            EventType.OPERATION_END_REQUESTED,
            revision,
            {"action": action.value},
            principal=principal,
            client_id=client_id,
        )
        return await self.attempt(attempt_uid), revision

    async def request_stop(
        self, *, principal: str, client_id: str, attempt_uid: str, option: PauseOption
    ) -> tuple[AttemptRecord, int]:
        """Ask for a live attempt's plan to pause and then abort, in one request.

        Asks for the pause as `request_pause` does, and for an abort unless an end was already asked for, which
        stands. Takes no revision and needs no control, so a stop never fails because the queue changed or because
        another principal holds control. The queue execution stops once the attempt ends, whatever its outcome.

        Parameters
        ----------
        principal : str
            Principal asking.
        client_id : str
            Client application the principal acts through.
        attempt_uid : str
            Claimed or running attempt.
        option : PauseOption
            How soon the plan pauses before it is aborted.

        Returns
        -------
        attempt : AttemptRecord
            The attempt, with ``pause_requested`` and ``end_requested`` set.
        revision : int
            The queue revision after the request; unchanged if nothing changed.

        Raises
        ------
        AttemptNotFound
            ``attempt_uid`` does not exist.
        AttemptNotLive
            ``attempt_uid`` has already ended.
        """
        self._require_active()
        attempt = await self._live_attempt(attempt_uid)
        pause = await self._ask_pause(attempt, option)
        end = attempt.end_requested is None
        if end:
            await self._ask_end(attempt, EndAction.ABORT)
        if pause is None and not end:
            return attempt, await self._revision()
        revision = await self._bump_revision()
        if pause is not None:
            await self._attempt_event(
                attempt,
                EventType.OPERATION_PAUSE_REQUESTED,
                revision,
                {"option": pause.value},
                principal=principal,
                client_id=client_id,
            )
        if end:
            await self._attempt_event(
                attempt,
                EventType.OPERATION_END_REQUESTED,
                revision,
                {"action": EndAction.ABORT.value},
                principal=principal,
                client_id=client_id,
            )
        return await self.attempt(attempt_uid), revision

    async def mark_attempt_paused(self, *, attempt_uid: str) -> tuple[AttemptRecord, int]:
        """Record that RE Manager reported a running attempt's plan paused.

        Recording it again changes nothing.

        Parameters
        ----------
        attempt_uid : str
            Running attempt.

        Returns
        -------
        attempt : AttemptRecord
            The attempt, with ``paused_at`` set.
        revision : int
            The queue revision after the change; unchanged if nothing changed.

        Raises
        ------
        AttemptNotFound
            ``attempt_uid`` does not exist.
        AttemptNotLive
            ``attempt_uid`` has already ended.
        InvalidAttemptTransition
            ``attempt_uid`` is not running.
        """
        self._require_active()
        attempt = await self._live_attempt(attempt_uid)
        if attempt.state is not AttemptState.RUNNING:
            raise InvalidAttemptTransition(attempt_uid, attempt.state, AttemptState.RUNNING)
        if attempt.paused_at is not None:
            return attempt, await self._revision()
        await self._conn.execute("UPDATE attempts SET paused_at=? WHERE attempt_uid=?", (self._now, attempt_uid))
        revision = await self._bump_revision()
        await self._attempt_event(attempt, EventType.OPERATION_PAUSED, revision, {})
        return await self.attempt(attempt_uid), revision

    async def mark_attempt_resumed(self, *, attempt_uid: str) -> tuple[AttemptRecord, int]:
        """Record that RE Manager reported a paused attempt's plan running again.

        Clears the resume asked for, and the pause asked for if the plan has paused since; a pause asked for
        after the plan paused stays asked for. Recording it again changes nothing.

        Parameters
        ----------
        attempt_uid : str
            Running attempt.

        Returns
        -------
        attempt : AttemptRecord
            The attempt, with ``paused_at`` cleared.
        revision : int
            The queue revision after the change; unchanged if nothing changed.

        Raises
        ------
        AttemptNotFound
            ``attempt_uid`` does not exist.
        AttemptNotLive
            ``attempt_uid`` has already ended.
        """
        self._require_active()
        attempt = await self._live_attempt(attempt_uid)
        if attempt.paused_at is None:
            return attempt, await self._revision()
        pending = attempt.pause_requested_at is not None and attempt.pause_requested_at > attempt.paused_at
        pause = attempt.pause_requested if pending else None
        await self._conn.execute(
            "UPDATE attempts SET paused_at=NULL, resume_requested_at=NULL, pause_requested=?, pause_requested_at=?"
            " WHERE attempt_uid=?",
            (None if pause is None else pause.value, attempt.pause_requested_at if pending else None, attempt_uid),
        )
        revision = await self._bump_revision()
        await self._attempt_event(attempt, EventType.OPERATION_RESUMED, revision, {})
        return await self.attempt(attempt_uid), revision

    async def close_worker(self, *, principal: str, client_id: str) -> WorkerRecord:
        """Hold the worker environment closed: the gateway closes it once idle and does not reopen it.

        Needs control. Holding it closed again changes nothing.

        Parameters
        ----------
        principal : str
            Principal asking.
        client_id : str
            Client application the principal acts through.

        Returns
        -------
        WorkerRecord

        Raises
        ------
        ControlRequired
            ``principal`` does not hold control.
        DispatchBlocked
            An execution is blocked until recovery is acknowledged.
        ExecutionActive
            An execution is running or stopping.
        """
        self._require_active()
        await self._require_control(principal)
        blocked = await self.blocked_execution()
        if blocked is not None:
            raise DispatchBlocked(blocked.queue_execution_uid)
        active = await self.active_execution()
        if active is not None:
            raise ExecutionActive(active.queue_execution_uid)
        worker = await self.worker()
        if worker.held_closed:
            return worker
        await self._conn.execute("UPDATE worker SET held_closed=1 WHERE singleton=1")
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.WORKER_CLOSE_REQUESTED,
            await self._revision(),
            {},
            client_id=client_id,
        )
        return await self.worker()

    async def open_worker(self, *, principal: str, client_id: str) -> WorkerRecord:
        """Let the gateway reopen the worker environment held closed.

        Needs control. Changes nothing if it is not held closed.

        Parameters
        ----------
        principal : str
            Principal asking.
        client_id : str
            Client application the principal acts through.

        Returns
        -------
        WorkerRecord

        Raises
        ------
        ControlRequired
            ``principal`` does not hold control.
        """
        self._require_active()
        await self._require_control(principal)
        worker = await self.worker()
        if not worker.held_closed:
            return worker
        await self._conn.execute("UPDATE worker SET held_closed=0 WHERE singleton=1")
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.WORKER_OPEN_REQUESTED,
            await self._revision(),
            {},
            client_id=client_id,
        )
        return await self.worker()

    async def request_worker_destroy(self, *, principal: str, client_id: str, note: str) -> WorkerRecord:
        """Ask for the worker to be killed, as a last resort.

        Needs no control: it only stops what runs. A running attempt then becomes ``unknown`` and blocks dispatch
        until recovery is acknowledged. Asking again before the gateway reports the worker gone changes nothing.

        Parameters
        ----------
        principal : str
            Principal asking.
        client_id : str
            Client application the principal acts through.
        note : str
            Why; recorded in the event.

        Returns
        -------
        WorkerRecord
            The worker, with ``destroy_requested_at`` set.

        Raises
        ------
        ValueError
            ``note`` is blank.
        """
        self._require_active()
        if not note.strip():
            raise ValueError("destroy note must not be blank")
        worker = await self.worker()
        if worker.destroy_requested_at is not None:
            return worker
        await self._conn.execute("UPDATE worker SET destroy_requested_at=? WHERE singleton=1", (self._now,))
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.WORKER_DESTROY_REQUESTED,
            await self._revision(),
            {"note": note},
            client_id=client_id,
        )
        return await self.worker()

    async def finish_worker_destroy(self, *, destroy_requested_at: int) -> None:
        """Record that RE Manager reported the worker environment gone after the destroy asked for.

        Parameters
        ----------
        destroy_requested_at : int
            When the destroy carried out was asked for; nothing changes unless it is still the pending one.
        """
        self._require_active()
        if (await self.worker()).destroy_requested_at != destroy_requested_at:
            return
        await self._conn.execute("UPDATE worker SET destroy_requested_at=NULL WHERE singleton=1")
        await self._append_event(
            ActorKind.SYSTEM, "worker-gateway", EventType.WORKER_DESTROYED, await self._revision(), {}
        )

    async def acknowledge_recovery(
        self,
        *,
        principal: str,
        client_id: str,
        expected_revision: int,
        note: str,
        fence: Callable[[], Mapping[str, Any]],
    ) -> tuple[QueueExecutionRecord, int]:
        """Clear the dispatch block by stopping the blocked execution, once the worker is provably stopped.

        Queued work stays queued; a new queue execution runs it.

        Parameters
        ----------
        principal : str
            Principal acknowledging.
        client_id : str
            Client application the principal acts through.
        expected_revision : int
            Queue revision the acknowledgement is based on.
        note : str
            What the operator checked; recorded in the ``worker.fenced`` event.
        fence : callable
            Returns JSON-serializable evidence that the worker runs nothing, recorded in the event, or raises
            if there is none. Called after every other check, so nothing is written without evidence.

        Returns
        -------
        record : QueueExecutionRecord
            The execution, now ``stopped``.
        revision : int
            The new queue revision.

        Raises
        ------
        ValueError
            ``note`` is blank.
        ControlRequired
            ``principal`` does not hold control.
        StaleRevision
            ``expected_revision`` is not the current revision.
        NotBlocked
            No execution is blocked.
        Exception
            Whatever ``fence`` raises.
        """
        self._require_active()
        if not note.strip():
            raise ValueError("recovery note must not be blank")
        await self._require_control(principal)
        await self._check_revision(expected_revision)
        blocked = await self.blocked_execution()
        if blocked is None:
            raise NotBlocked()
        evidence = dict(fence())
        queue_execution_uid = blocked.queue_execution_uid
        await self._conn.execute(
            "UPDATE queue_executions SET state=?, updated_at=? WHERE queue_execution_uid=?",
            (QueueExecutionState.STOPPED.value, self._now, queue_execution_uid),
        )
        revision = await self._bump_revision()
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.WORKER_FENCED,
            revision,
            {"note": note, "status": evidence},
            client_id=client_id,
            queue_execution_uid=queue_execution_uid,
        )
        await self._append_event(
            ActorKind.PRINCIPAL,
            principal,
            EventType.QUEUE_EXECUTION_STOPPED,
            revision,
            {},
            client_id=client_id,
            queue_execution_uid=queue_execution_uid,
        )
        return await self.queue_execution(queue_execution_uid), revision

    async def _check_revision(self, expected: int) -> None:
        current = await self._revision()
        if current != expected:
            raise StaleRevision(expected, current)

    async def _require_control(self, principal: str) -> ControlRecord:
        # Control is the principal's: every client acting as it may use it, whichever client claimed it.
        control = await self.control()
        if control is None or control.holder != principal:
            raise ControlRequired(principal)
        return control

    async def _pending_proposal(
        self, proposal_uid: str, version: int, *, proposer: str | None = None
    ) -> ProposalRecord:
        # Checked in this order: exists, made by ``proposer`` (if given), pending, still at ``version``.
        record = await self.proposal(proposal_uid)
        if proposer is not None and record.proposed_by != proposer:
            raise NotProposer(proposer, proposal_uid)
        if record.state is not ProposalState.PENDING:
            raise ProposalNotPending(proposal_uid, record.state)
        if record.version != version:
            raise StaleProposal(proposal_uid, version, record.version)
        return record

    async def _grant_control(self, principal: str) -> ControlRecord:
        record = ControlRecord(str(uuid.uuid4()), principal, self._now)
        await self._conn.execute("DELETE FROM control")
        await self._conn.execute(
            "INSERT INTO control(singleton, control_uid, holder, acquired_at) VALUES (1, ?, ?, ?)",
            (record.control_uid, record.holder, record.acquired_at),
        )
        return record

    async def _queued_uids(self) -> list[str]:
        rows = await _fetchall(self._conn, "SELECT operation_uid FROM queue_entries ORDER BY position")
        return [row["operation_uid"] for row in rows]

    async def _place(self, operation_uids: Sequence[str], position: int | None) -> None:
        # Puts newly inserted operations in the queue, in order: appended if ``position`` is None, else inserted
        # from queue index ``position`` on.
        if position is None:
            await self._conn.executemany(
                "INSERT INTO queue_entries(operation_uid, position)"
                " VALUES (?, (SELECT COALESCE(MAX(position), -1) + 1 FROM queue_entries))",
                [(uid,) for uid in operation_uids],
            )
            return
        current = await self._queued_uids()
        if position > len(current):
            raise InvalidPosition(position, len(current))
        order = [*current[:position], *operation_uids, *current[position:]]
        await self._conn.execute("DELETE FROM queue_entries")
        await self._conn.executemany(
            "INSERT INTO queue_entries(operation_uid, position) VALUES (?, ?)",
            [(uid, index) for index, uid in enumerate(order)],
        )

    async def _cancel_queued(self, principal: str, client_id: str, operation_uids: Sequence[str]) -> int:
        # Cancels queued operations in order, bumping the revision once, and ends the active execution if nothing
        # is left to run; returns the new revision. Raises if one is not queued, so its transaction writes nothing.
        for uid in operation_uids:
            await self._pending_operation(uid)
            await self._conn.execute("DELETE FROM queue_entries WHERE operation_uid=?", (uid,))
            await self._set_operation_state(uid, OperationState.CANCELLED)
        revision = await self._bump_revision()
        for uid in operation_uids:
            await self._append_event(
                ActorKind.PRINCIPAL,
                principal,
                EventType.OPERATION_CANCELLED,
                revision,
                {},
                client_id=client_id,
                operation_uid=uid,
            )
        # Cancelling the last queued operation while nothing runs leaves nothing to claim.
        await self._end_execution_if_done(ActorKind.PRINCIPAL, principal, revision, client_id=client_id)
        return revision

    async def _queue_is_empty(self) -> bool:
        return await _fetchone(self._conn, "SELECT 1 FROM queue_entries LIMIT 1") is None

    async def _running_execution_uid(self) -> str | None:
        execution = await self.active_execution()
        if execution is None or execution.state is not QueueExecutionState.RUNNING:
            return None
        return execution.queue_execution_uid

    async def _has_live_attempt(self) -> bool:
        return (
            await _fetchone(self._conn, "SELECT 1 FROM attempts WHERE state IN ('claimed', 'running') LIMIT 1")
            is not None
        )

    async def _end_execution_if_done(
        self,
        actor_kind: ActorKind,
        actor_id: str,
        revision: int,
        *,
        client_id: str | None = None,
        stop: bool = False,
    ) -> None:
        # Ends the active execution once nothing is claimed or running: stopped if asked to stop, completed if
        # nothing is left to claim, unless it is kept open. Runs inside a change that has already bumped the
        # revision.
        execution = await self.active_execution()
        if execution is None or await self._has_live_attempt():
            return
        if stop or execution.state is QueueExecutionState.STOPPING:
            state, event_type = QueueExecutionState.STOPPED, EventType.QUEUE_EXECUTION_STOPPED
        elif not execution.keep_open and await self._queue_is_empty():
            state, event_type = QueueExecutionState.COMPLETED, EventType.QUEUE_EXECUTION_COMPLETED
        else:
            return
        queue_execution_uid = execution.queue_execution_uid
        await self._conn.execute(
            "UPDATE queue_executions SET state=?, updated_at=? WHERE queue_execution_uid=?",
            (state.value, self._now, queue_execution_uid),
        )
        await self._append_event(
            actor_kind,
            actor_id,
            event_type,
            revision,
            {},
            client_id=client_id,
            queue_execution_uid=queue_execution_uid,
        )

    async def _block_execution(self, attempt: AttemptRecord, revision: int) -> None:
        # A live attempt implies its execution is running or stopping; blocked, it claims nothing more.
        await self._conn.execute(
            "UPDATE queue_executions SET state=?, updated_at=? WHERE queue_execution_uid=?",
            (QueueExecutionState.BLOCKED.value, self._now, attempt.queue_execution_uid),
        )
        await self._append_event(
            ActorKind.SCHEDULER,
            attempt.queue_execution_uid,
            EventType.QUEUE_EXECUTION_BLOCKED,
            revision,
            {},
            queue_execution_uid=attempt.queue_execution_uid,
            attempt_uid=attempt.attempt_uid,
        )

    async def _bump_revision(self) -> int:
        await self._conn.execute("UPDATE store_metadata SET queue_revision = queue_revision + 1 WHERE singleton=1")
        return await self._revision()

    async def _pending_operation(self, operation_uid: str) -> OperationRecord:
        record = await self.operation(operation_uid)
        if record.state is not OperationState.QUEUED:
            raise OperationNotPending(operation_uid, record.state)
        return record

    async def _live_attempt(self, attempt_uid: str) -> AttemptRecord:
        attempt = await self.attempt(attempt_uid)
        if attempt.state not in (AttemptState.CLAIMED, AttemptState.RUNNING):
            raise AttemptNotLive(attempt_uid, attempt.state)
        return attempt

    async def _ask_pause(self, attempt: AttemptRecord, option: PauseOption) -> PauseOption | None:
        # Asks for the stronger of ``option`` and the pause already asked for, cancelling a resume not yet
        # observed; returns the pause now asked for, or None if nothing changed.
        current = attempt.pause_requested
        pause = PauseOption.IMMEDIATE if PauseOption.IMMEDIATE in (current, option) else option
        if pause is current and attempt.resume_requested_at is None:
            return None
        await self._conn.execute(
            "UPDATE attempts SET pause_requested=?, pause_requested_at=?, resume_requested_at=NULL"
            " WHERE attempt_uid=?",
            (pause.value, self._now, attempt.attempt_uid),
        )
        return pause

    async def _ask_end(self, attempt: AttemptRecord, action: EndAction) -> None:
        # An end supersedes a resume not yet observed: the plan is to end from its pause.
        await self._conn.execute(
            "UPDATE attempts SET end_requested=?, end_requested_at=?, resume_requested_at=NULL"
            " WHERE attempt_uid=?",
            (action.value, self._now, attempt.attempt_uid),
        )

    async def _attempt_event(
        self,
        attempt: AttemptRecord,
        event_type: EventType,
        revision: int,
        payload: Mapping[str, Any],
        *,
        principal: str | None = None,
        client_id: str | None = None,
    ) -> None:
        # An event about ``attempt``, caused by ``principal``, or else by the scheduler for its queue execution.
        if principal is None:
            actor_kind, actor_id = ActorKind.SCHEDULER, attempt.queue_execution_uid
        else:
            actor_kind, actor_id = ActorKind.PRINCIPAL, principal
        await self._append_event(
            actor_kind,
            actor_id,
            event_type,
            revision,
            payload,
            client_id=client_id,
            operation_uid=attempt.operation_uid,
            queue_execution_uid=attempt.queue_execution_uid,
            attempt_uid=attempt.attempt_uid,
        )

    async def _set_operation_state(self, operation_uid: str, state: OperationState) -> None:
        # MAX keeps updated_at >= submitted_at (a CHECK) if the clock stepped backwards.
        await self._conn.execute(
            "UPDATE operations SET state=?, updated_at=MAX(?, submitted_at) WHERE operation_uid=?",
            (state.value, self._now, operation_uid),
        )

    async def _insert_operation(
        self,
        principal: str,
        client_id: str,
        operation_id: str,
        operation_version: str,
        parameters: Mapping[str, Any],
        descriptor_sha256: str,
        *,
        proposal_uid: str | None = None,
    ) -> OperationRecord:
        operation_uid = str(uuid.uuid4())
        parameters_json = _dumps(dict(parameters))
        # ``seq`` orders operations by insertion; it is never reused.
        await self._conn.execute(
            "INSERT INTO operations(operation_uid, seq, operation_id, operation_version, parameters_json,"
            " descriptor_sha256, submitted_by, submitted_via, submitted_at, state, updated_at, replaced_by,"
            " proposal_uid) VALUES (?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM operations), ?, ?, ?, ?, ?, ?, ?,"
            " ?, ?, NULL, ?)",
            (
                operation_uid,
                operation_id,
                operation_version,
                parameters_json,
                descriptor_sha256,
                principal,
                client_id,
                self._now,
                OperationState.QUEUED.value,
                self._now,
                proposal_uid,
            ),
        )
        # Return the stored representation, identical to what a later read produces.
        return OperationRecord(
            operation_uid=operation_uid,
            operation_id=operation_id,
            operation_version=operation_version,
            parameters=json.loads(parameters_json),
            descriptor_sha256=descriptor_sha256,
            submitted_by=principal,
            submitted_via=client_id,
            submitted_at=self._now,
            state=OperationState.QUEUED,
            updated_at=self._now,
            replaced_by=None,
            proposal_uid=proposal_uid,
            attempt_uid=None,
        )

    async def _append_event(
        self,
        actor_kind: ActorKind,
        actor_id: str,
        event_type: EventType,
        queue_revision: int,
        payload: Mapping[str, Any],
        *,
        client_id: str | None = None,
        operation_uid: str | None = None,
        queue_execution_uid: str | None = None,
        attempt_uid: str | None = None,
        proposal_uid: str | None = None,
    ) -> None:
        # ``client_id`` names the client a principal acted through; a CHECK requires it for exactly those events.
        await self._conn.execute(
            "INSERT INTO events(timestamp, actor_kind, actor_id, client_id, event_type, operation_uid,"
            " queue_execution_uid, attempt_uid, proposal_uid, queue_revision, payload_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self._now,
                actor_kind.value,
                actor_id,
                client_id,
                event_type.value,
                operation_uid,
                queue_execution_uid,
                attempt_uid,
                proposal_uid,
                queue_revision,
                _dumps(dict(payload)),
            ),
        )
        self._inserted_events = True

    async def _idempotent_response(self, scope: IdempotencyScope, request_hash: str) -> StoredResponse | None:
        row = await _fetchone(
            self._conn,
            "SELECT request_hash, status_code, body_json, etag FROM idempotency_records"
            " WHERE principal=? AND method=? AND path=? AND idempotency_key=?",
            (scope.principal, scope.method, scope.path, scope.key),
        )
        if row is None:
            return None
        if row["request_hash"] != request_hash:
            raise IdempotencyConflict()
        return StoredResponse(row["status_code"], json.loads(row["body_json"]), row["etag"])

    async def _record_idempotent_response(
        self, scope: IdempotencyScope, request_hash: str, response: StoredResponse
    ) -> None:
        await self._conn.execute(
            "INSERT INTO idempotency_records(principal, method, path, idempotency_key, request_hash,"
            " status_code, body_json, etag, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                scope.principal,
                scope.method,
                scope.path,
                scope.key,
                request_hash,
                response.status_code,
                _dumps(response.body),
                response.etag,
                self._now,
            ),
        )


def _submitted_payload(record: OperationRecord) -> dict[str, Any]:
    return {
        "operation_id": record.operation_id,
        "operation_version": record.operation_version,
        "parameters": record.parameters,
        "descriptor_sha256": record.descriptor_sha256,
    }
