"""Blocking client of the v2 controller's HTTP API, running the asynchronous one on a thread of its own."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import ssl
import threading
from collections.abc import AsyncGenerator, Callable, Coroutine, Generator, Mapping, Sequence
from typing import Any, Literal, Self, TypeVar

from .async_client import AsyncQueueServerClient
from .errors import StaleRevision
from .models import (
    ActiveExecution,
    Attempt,
    Control,
    Event,
    Identity,
    Operation,
    OperationCatalog,
    Proposal,
    Queue,
    QueueExecution,
    Readiness,
    Suspension,
    Worker,
)

T = TypeVar("T")


class _LoopThread:
    """An event loop running in a daemon thread of its own."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, name="bluesky-httpserver-client", daemon=True
        )
        self._thread.start()

    def run(self, coroutine: Coroutine[Any, Any, T], context: contextvars.Context | None = None) -> T:
        """Run ``coroutine`` on the loop, in ``context`` if given, and return its result; an interruption cancels
        it."""
        ended = threading.Event()
        tasks: list[asyncio.Task[T]] = []

        def start() -> None:
            task = self._loop.create_task(coroutine, context=context)
            task.add_done_callback(lambda _: ended.set())
            tasks.append(task)

        self._loop.call_soon_threadsafe(start)
        try:
            ended.wait()
        except BaseException:
            # Interrupted, e.g. by Ctrl-C: stop the coroutine and wait until it has, so what it used can be used
            # again. Callbacks run in order, so the task exists by the time it is cancelled.
            self._loop.call_soon_threadsafe(lambda: tasks[0].cancel())
            ended.wait()
            raise
        return tasks[0].result()

    def close(self) -> None:
        """Cancel what still runs on the loop, then stop the loop and its thread."""

        async def cancel_others() -> None:
            current = asyncio.current_task()
            others = [task for task in asyncio.all_tasks() if task is not current]
            for task in others:
                task.cancel()
            await asyncio.gather(*others, return_exceptions=True)
            await self._loop.shutdown_asyncgens()

        self.run(cancel_others())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()
        self._loop.close()


async def _next(events: AsyncGenerator[Event, None]) -> Event:
    return await anext(events)


class QueueServerClient:
    """Blocking client of the v2 controller's HTTP API; see `AsyncQueueServerClient`.

    A client may be shared by threads. Each thread's queue edits are based on the queue that thread read, as each
    task's are with `AsyncQueueServerClient`. Use it as ``with``, or call `close` when done.

    Parameters
    ----------
    base_url : str
        Address of the controller, e.g. ``https://controller.example``.
    token : str or callable
        Bearer token, or a callable called before each request that returns one, so a long-lived client can
        refresh it. The callable is called on the client's own thread.
    timeout_seconds : float, optional
        Timeout of each network operation: connecting, sending, or waiting for a response.
    verify : ssl.SSLContext or bool, optional
        How to verify the server's TLS certificate; True uses the system's trusted certificates.
    retries : int, optional
        Most times a mutation is resent after a network error or a 502, 503 or 504.
    retry_seconds : float, optional
        Wait before the first resend; each further one waits about twice as long.
    """

    def __init__(
        self,
        base_url: str,
        token: str | Callable[[], str],
        *,
        timeout_seconds: float = 10.0,
        verify: ssl.SSLContext | bool = True,
        retries: int = 3,
        retry_seconds: float = 0.5,
    ) -> None:
        self._loop = _LoopThread()
        self._client = AsyncQueueServerClient(
            base_url,
            token,
            timeout_seconds=timeout_seconds,
            verify=verify,
            retries=retries,
            retry_seconds=retry_seconds,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _run(self, coroutine: Coroutine[Any, Any, T]) -> T:
        """Run ``coroutine`` on the client's thread in a copy of the calling thread's context, then copy the
        queue revision it leaves back, so each thread has its own."""
        context = contextvars.copy_context()
        try:
            return self._loop.run(coroutine, context)
        finally:
            basis = self._client._basis
            basis.set(context.get(basis))

    def close(self) -> None:
        """Close the client's connections, then stop its thread."""
        self._loop.run(self._client.aclose())
        self._loop.close()

    @property
    def revision(self) -> int | None:
        """`AsyncQueueServerClient.revision`, of the calling thread."""
        return self._client.revision

    def readiness(self) -> Readiness:
        """Blocking `AsyncQueueServerClient.readiness`."""
        return self._run(self._client.readiness())

    def catalog(self) -> OperationCatalog:
        """Blocking `AsyncQueueServerClient.catalog`."""
        return self._run(self._client.catalog())

    def queue(self) -> Queue:
        """Blocking `AsyncQueueServerClient.queue`."""
        return self._run(self._client.queue())

    def operation(self, operation_uid: str) -> Operation:
        """Blocking `AsyncQueueServerClient.operation`."""
        return self._run(self._client.operation(operation_uid))

    def operations(
        self,
        *,
        states: Sequence[str] = (),
        submitted_by: str | None = None,
        before: str | None = None,
        limit: int = 100,
    ) -> list[Operation]:
        """Blocking `AsyncQueueServerClient.operations`."""
        return self._run(
            self._client.operations(states=states, submitted_by=submitted_by, before=before, limit=limit)
        )

    def attempt(self, attempt_uid: str) -> Attempt:
        """Blocking `AsyncQueueServerClient.attempt`."""
        return self._run(self._client.attempt(attempt_uid))

    def queue_execution(self, queue_execution_uid: str) -> QueueExecution:
        """Blocking `AsyncQueueServerClient.queue_execution`."""
        return self._run(self._client.queue_execution(queue_execution_uid))

    def active_execution(self) -> ActiveExecution:
        """Blocking `AsyncQueueServerClient.active_execution`."""
        return self._run(self._client.active_execution())

    def control(self) -> Control | None:
        """Blocking `AsyncQueueServerClient.control`."""
        return self._run(self._client.control())

    def proposals(
        self, state: Literal["pending", "withdrawn", "rejected", "approved"] = "pending", limit: int = 100
    ) -> list[Proposal]:
        """Blocking `AsyncQueueServerClient.proposals`."""
        return self._run(self._client.proposals(state, limit))

    def proposal(self, proposal_uid: str) -> Proposal:
        """Blocking `AsyncQueueServerClient.proposal`."""
        return self._run(self._client.proposal(proposal_uid))

    def events(self, after: int = 0, limit: int = 100) -> list[Event]:
        """Blocking `AsyncQueueServerClient.events`."""
        return self._run(self._client.events(after, limit))

    def claim_control(self, *, idempotency_key: str | None = None) -> Control:
        """Blocking `AsyncQueueServerClient.claim_control`."""
        return self._run(self._client.claim_control(idempotency_key=idempotency_key))

    def release_control(self, *, control_uid: str | None = None, idempotency_key: str | None = None) -> None:
        """Blocking `AsyncQueueServerClient.release_control`."""
        return self._run(self._client.release_control(control_uid=control_uid, idempotency_key=idempotency_key))

    def take_control(self, note: str, *, idempotency_key: str | None = None) -> Control:
        """Blocking `AsyncQueueServerClient.take_control`."""
        return self._run(self._client.take_control(note, idempotency_key=idempotency_key))

    def propose(
        self,
        note: str,
        operations: Sequence[tuple[str, str, Mapping[str, Any]]],
        *,
        idempotency_key: str | None = None,
    ) -> Proposal:
        """Blocking `AsyncQueueServerClient.propose`."""
        return self._run(self._client.propose(note, operations, idempotency_key=idempotency_key))

    def revise_proposal(
        self,
        proposal_uid: str,
        version: int,
        note: str,
        operations: Sequence[tuple[str, str, Mapping[str, Any]]],
        *,
        idempotency_key: str | None = None,
    ) -> Proposal:
        """Blocking `AsyncQueueServerClient.revise_proposal`."""
        return self._run(
            self._client.revise_proposal(proposal_uid, version, note, operations, idempotency_key=idempotency_key)
        )

    def withdraw_proposal(
        self, proposal_uid: str, version: int, *, idempotency_key: str | None = None
    ) -> Proposal:
        """Blocking `AsyncQueueServerClient.withdraw_proposal`."""
        return self._run(self._client.withdraw_proposal(proposal_uid, version, idempotency_key=idempotency_key))

    def reject_proposal(
        self, proposal_uid: str, version: int, note: str, *, idempotency_key: str | None = None
    ) -> Proposal:
        """Blocking `AsyncQueueServerClient.reject_proposal`."""
        return self._run(
            self._client.reject_proposal(proposal_uid, version, note, idempotency_key=idempotency_key)
        )

    def approve_proposal(
        self,
        proposal_uid: str,
        version: int,
        *,
        revision: int | None = None,
        idempotency_key: str | None = None,
    ) -> Proposal:
        """Blocking `AsyncQueueServerClient.approve_proposal`."""
        return self._run(
            self._client.approve_proposal(
                proposal_uid, version, revision=revision, idempotency_key=idempotency_key
            )
        )

    def whoami(self) -> Identity:
        """Blocking `AsyncQueueServerClient.whoami`."""
        return self._run(self._client.whoami())

    def suspensions(self) -> list[Suspension]:
        """Blocking `AsyncQueueServerClient.suspensions`."""
        return self._run(self._client.suspensions())

    def suspend(
        self,
        kind: Literal["principal", "client"],
        subject: str,
        note: str,
        *,
        idempotency_key: str | None = None,
    ) -> Suspension:
        """Blocking `AsyncQueueServerClient.suspend`."""
        return self._run(self._client.suspend(kind, subject, note, idempotency_key=idempotency_key))

    def lift_suspension(
        self, kind: Literal["principal", "client"], subject: str, *, idempotency_key: str | None = None
    ) -> list[Suspension]:
        """Blocking `AsyncQueueServerClient.lift_suspension`."""
        return self._run(self._client.lift_suspension(kind, subject, idempotency_key=idempotency_key))

    def submit(
        self,
        operation_id: str,
        operation_version: str,
        parameters: Mapping[str, Any],
        *,
        position: int | None = None,
        revision: int | None = None,
        idempotency_key: str | None = None,
    ) -> Operation:
        """Blocking `AsyncQueueServerClient.submit`."""
        return self._run(
            self._client.submit(
                operation_id,
                operation_version,
                parameters,
                position=position,
                revision=revision,
                idempotency_key=idempotency_key,
            )
        )

    def submit_many(
        self,
        operations: Sequence[tuple[str, str, Mapping[str, Any]]],
        *,
        position: int | None = None,
        revision: int | None = None,
        idempotency_key: str | None = None,
    ) -> list[Operation]:
        """Blocking `AsyncQueueServerClient.submit_many`."""
        return self._run(
            self._client.submit_many(
                operations, position=position, revision=revision, idempotency_key=idempotency_key
            )
        )

    def replace(
        self,
        operation_uid: str,
        operation_id: str,
        operation_version: str,
        parameters: Mapping[str, Any],
        *,
        revision: int | None = None,
        idempotency_key: str | None = None,
    ) -> Operation:
        """Blocking `AsyncQueueServerClient.replace`."""
        return self._run(
            self._client.replace(
                operation_uid,
                operation_id,
                operation_version,
                parameters,
                revision=revision,
                idempotency_key=idempotency_key,
            )
        )

    def cancel(
        self, operation_uid: str, *, revision: int | None = None, idempotency_key: str | None = None
    ) -> Operation:
        """Blocking `AsyncQueueServerClient.cancel`."""
        return self._run(self._client.cancel(operation_uid, revision=revision, idempotency_key=idempotency_key))

    def cancel_many(
        self, operation_uids: Sequence[str], *, revision: int | None = None, idempotency_key: str | None = None
    ) -> list[Operation]:
        """Blocking `AsyncQueueServerClient.cancel_many`."""
        return self._run(
            self._client.cancel_many(operation_uids, revision=revision, idempotency_key=idempotency_key)
        )

    def clear_queue(self, *, revision: int | None = None, idempotency_key: str | None = None) -> Queue:
        """Blocking `AsyncQueueServerClient.clear_queue`."""
        return self._run(self._client.clear_queue(revision=revision, idempotency_key=idempotency_key))

    def reorder(
        self, operation_uids: Sequence[str], *, revision: int | None = None, idempotency_key: str | None = None
    ) -> Queue:
        """Blocking `AsyncQueueServerClient.reorder`."""
        return self._run(self._client.reorder(operation_uids, revision=revision, idempotency_key=idempotency_key))

    def start_execution(
        self,
        policy: Literal["stop_on_failure", "continue_on_failure"] = "stop_on_failure",
        *,
        keep_open: bool = False,
        revision: int | None = None,
        idempotency_key: str | None = None,
    ) -> QueueExecution:
        """Blocking `AsyncQueueServerClient.start_execution`."""
        return self._run(
            self._client.start_execution(
                policy, keep_open=keep_open, revision=revision, idempotency_key=idempotency_key
            )
        )

    def stop_after_current(
        self, queue_execution_uid: str, *, revision: int | None = None, idempotency_key: str | None = None
    ) -> QueueExecution:
        """Blocking `AsyncQueueServerClient.stop_after_current`."""
        return self._run(
            self._client.stop_after_current(
                queue_execution_uid, revision=revision, idempotency_key=idempotency_key
            )
        )

    def cancel_stop(
        self, queue_execution_uid: str, *, revision: int | None = None, idempotency_key: str | None = None
    ) -> QueueExecution:
        """Blocking `AsyncQueueServerClient.cancel_stop`."""
        return self._run(
            self._client.cancel_stop(queue_execution_uid, revision=revision, idempotency_key=idempotency_key)
        )

    def safe_stop(self, attempt_uid: str, *, idempotency_key: str | None = None) -> Attempt:
        """Blocking `AsyncQueueServerClient.safe_stop`."""
        return self._run(self._client.safe_stop(attempt_uid, idempotency_key=idempotency_key))

    def stop_now(self, attempt_uid: str, *, idempotency_key: str | None = None) -> Attempt:
        """Blocking `AsyncQueueServerClient.stop_now`."""
        return self._run(self._client.stop_now(attempt_uid, idempotency_key=idempotency_key))

    def pause(
        self,
        attempt_uid: str,
        option: Literal["deferred", "immediate"] = "deferred",
        *,
        idempotency_key: str | None = None,
    ) -> Attempt:
        """Blocking `AsyncQueueServerClient.pause`."""
        return self._run(self._client.pause(attempt_uid, option, idempotency_key=idempotency_key))

    def resume(self, attempt_uid: str, *, idempotency_key: str | None = None) -> Attempt:
        """Blocking `AsyncQueueServerClient.resume`."""
        return self._run(self._client.resume(attempt_uid, idempotency_key=idempotency_key))

    def stop(self, attempt_uid: str, *, idempotency_key: str | None = None) -> Attempt:
        """Blocking `AsyncQueueServerClient.stop`."""
        return self._run(self._client.stop(attempt_uid, idempotency_key=idempotency_key))

    def abort(self, attempt_uid: str, *, idempotency_key: str | None = None) -> Attempt:
        """Blocking `AsyncQueueServerClient.abort`."""
        return self._run(self._client.abort(attempt_uid, idempotency_key=idempotency_key))

    def halt(self, attempt_uid: str, *, idempotency_key: str | None = None) -> Attempt:
        """Blocking `AsyncQueueServerClient.halt`."""
        return self._run(self._client.halt(attempt_uid, idempotency_key=idempotency_key))

    def worker(self) -> Worker:
        """Blocking `AsyncQueueServerClient.worker`."""
        return self._run(self._client.worker())

    def close_worker(self, *, idempotency_key: str | None = None) -> Worker:
        """Blocking `AsyncQueueServerClient.close_worker`."""
        return self._run(self._client.close_worker(idempotency_key=idempotency_key))

    def open_worker(self, *, idempotency_key: str | None = None) -> Worker:
        """Blocking `AsyncQueueServerClient.open_worker`."""
        return self._run(self._client.open_worker(idempotency_key=idempotency_key))

    def destroy_worker(self, note: str, *, idempotency_key: str | None = None) -> Worker:
        """Blocking `AsyncQueueServerClient.destroy_worker`."""
        return self._run(self._client.destroy_worker(note, idempotency_key=idempotency_key))

    def acknowledge_recovery(
        self, note: str, *, revision: int | None = None, idempotency_key: str | None = None
    ) -> QueueExecution:
        """Blocking `AsyncQueueServerClient.acknowledge_recovery`."""
        return self._run(
            self._client.acknowledge_recovery(note, revision=revision, idempotency_key=idempotency_key)
        )

    def edit_queue(self, edit: Callable[[Queue], T], *, attempts: int = 3) -> T:
        """Blocking `AsyncQueueServerClient.edit_queue`; ``edit`` runs on the caller's thread."""
        for _ in range(attempts - 1):
            try:
                return edit(self.queue())
            except StaleRevision:
                pass
        return edit(self.queue())

    @contextlib.contextmanager
    def hold_control(self, *, release: bool = True) -> Generator[Control, None, None]:
        """Blocking `AsyncQueueServerClient.hold_control`."""
        manager = self._client.hold_control(release=release)
        control = self._run(manager.__aenter__())
        try:
            yield control
        except BaseException as error:
            if not self._run(manager.__aexit__(type(error), error, error.__traceback__)):
                raise
        else:
            self._run(manager.__aexit__(None, None, None))

    def stream_events(
        self,
        after: int = 0,
        *,
        reconnect_seconds: float = 1.0,
        max_reconnect_seconds: float = 30.0,
        idle_timeout_seconds: float = 60.0,
    ) -> Generator[Event, None, None]:
        """Blocking `AsyncQueueServerClient.stream_events`; closing the generator closes the stream."""
        events = self._client.stream_events(
            after,
            reconnect_seconds=reconnect_seconds,
            max_reconnect_seconds=max_reconnect_seconds,
            idle_timeout_seconds=idle_timeout_seconds,
        )
        try:
            while True:
                yield self._run(_next(events))
        finally:
            self._run(events.aclose())
