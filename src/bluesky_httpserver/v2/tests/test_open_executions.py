from __future__ import annotations

import pytest

from bluesky_httpserver.v2.store import (
    ControlRequired,
    EventType,
    ExecutionNotStopping,
    QueueExecutionRecord,
    QueueExecutionState,
    Store,
)

from .conftest import CLIENT, claimed, finish, start, stop, submit


async def cancel_stop(
    store: Store, revision: int, queue_execution_uid: str, *, principal: str = "alice"
) -> tuple[QueueExecutionRecord, int]:
    return await store.write(
        lambda tx: tx.cancel_stop_queue_execution(
            principal=principal,
            client_id=CLIENT,
            expected_revision=revision,
            queue_execution_uid=queue_execution_uid,
        )
    )


async def state_of(store: Store, queue_execution_uid: str) -> QueueExecutionState:
    return (await store.read(lambda tx: tx.queue_execution(queue_execution_uid))).state


@pytest.mark.asyncio
async def test_an_open_execution_runs_until_stopped(store):
    execution, revision = await start(store, 0, keep_open=True)
    assert (execution.state, execution.keep_open) == (QueueExecutionState.RUNNING, True)
    (started,) = [e for e in await store.events_after(0) if e.event_type is EventType.QUEUE_EXECUTION_STARTED]
    assert (started.payload["keep_open"], started.payload["operation_uids"]) == (True, [])
    x = execution.queue_execution_uid

    await submit(store, revision)
    attempt, _, _ = await claimed(store)
    _, revision = await finish(store, attempt.attempt_uid)
    assert await state_of(store, x) is QueueExecutionState.RUNNING

    later, revision = await submit(store, revision)
    second, operation, revision = await claimed(store)
    assert operation.operation_uid == later.operation_uid
    _, revision = await finish(store, second.attempt_uid)

    stopped, _ = await stop(store, revision, x)
    assert stopped.state is QueueExecutionState.STOPPED


@pytest.mark.asyncio
async def test_a_pending_stop_can_be_cancelled_by_the_holder_of_control(store):
    execution, revision = await start(store, 0, keep_open=True)
    x = execution.queue_execution_uid
    _, revision = await submit(store, revision)
    attempt, _, revision = await claimed(store)
    stopping, revision = await stop(store, revision, x)
    assert stopping.state is QueueExecutionState.STOPPING

    with pytest.raises(ControlRequired):
        await cancel_stop(store, revision, x, principal="bob")
    running, revision = await cancel_stop(store, revision, x)
    assert running.state is QueueExecutionState.RUNNING
    last = (await store.events_after(0, 1000))[-1]
    assert (last.event_type, last.queue_execution_uid, last.queue_revision, last.payload) == (
        EventType.QUEUE_EXECUTION_STOP_CANCELLED,
        x,
        revision,
        {},
    )
    with pytest.raises(ExecutionNotStopping, match="is running, not stopping"):
        await cancel_stop(store, revision, x)

    await finish(store, attempt.attempt_uid)
    assert await state_of(store, x) is QueueExecutionState.RUNNING
