from __future__ import annotations

from collections.abc import Sequence

import pytest

from bluesky_httpserver.v2.store import (
    EventType,
    InvalidPosition,
    OperationNotPending,
    OperationRecord,
    OperationSpec,
    OperationState,
    QueueExecutionState,
    QueueSnapshot,
    Store,
)

from .conftest import CLIENT, claimed, finish, revision_and_event_count, start, submit


async def submit_many(
    store: Store, revision: int, nums: Sequence[int], position: int | None = None
) -> tuple[list[OperationRecord], int]:
    operations = [OperationSpec("demo.count", "1", {"num": num}, "0" * 64) for num in nums]
    return await store.write(
        lambda tx: tx.submit_many(
            principal="alice",
            client_id=CLIENT,
            expected_revision=revision,
            operations=operations,
            position=position,
        )
    )


async def cancel_many(
    store: Store, revision: int, operation_uids: Sequence[str]
) -> tuple[list[OperationRecord], int]:
    return await store.write(
        lambda tx: tx.cancel_many(
            principal="alice", client_id=CLIENT, expected_revision=revision, operation_uids=operation_uids
        )
    )


async def clear(store: Store, revision: int) -> QueueSnapshot:
    return await store.write(
        lambda tx: tx.clear_queue(principal="alice", client_id=CLIENT, expected_revision=revision)
    )


async def queued_nums(store: Store) -> list[int]:
    return [operation.parameters["num"] for operation in (await store.read(lambda tx: tx.queue())).pending]


@pytest.mark.asyncio
async def test_submit_inserts_at_a_position(store):
    await submit_many(store, 0, [1, 2])
    await submit(store, 1, parameters={"num": 0}, position=0)
    await submit(store, 2, parameters={"num": 3}, position=3)
    assert await queued_nums(store) == [0, 1, 2, 3]

    before = await revision_and_event_count(store)
    with pytest.raises(InvalidPosition, match="position 5 is beyond the end of the queue of 4 operations"):
        await submit(store, 3, parameters={"num": 9}, position=5)
    assert await revision_and_event_count(store) == before
    assert await queued_nums(store) == [0, 1, 2, 3]


@pytest.mark.asyncio
async def test_submit_many_is_one_edit(store):
    await submit_many(store, 0, [0, 4])
    before = await store.events_after(0)
    records, revision = await submit_many(store, 1, [1, 2, 3], position=1)

    assert revision == 2
    assert await queued_nums(store) == [0, 1, 2, 3, 4]
    events = await store.events_after(before[-1].event_id)
    assert [(e.event_type, e.operation_uid, e.payload["position"], e.queue_revision) for e in events] == [
        (EventType.OPERATION_SUBMITTED, record.operation_uid, position, 2)
        for record, position in zip(records, (1, 2, 3), strict=True)
    ]
    appended = [e for e in before if e.event_type is EventType.OPERATION_SUBMITTED]
    assert all("position" not in e.payload for e in appended)


@pytest.mark.asyncio
async def test_cancel_many_cancels_all_or_none(store):
    (a, b, c), revision = await submit_many(store, 0, [1, 2, 3])
    await cancel_many(store, revision, [c.operation_uid])
    before = await revision_and_event_count(store)

    with pytest.raises(OperationNotPending):
        await cancel_many(store, revision + 1, [a.operation_uid, c.operation_uid])
    with pytest.raises(OperationNotPending):
        await cancel_many(store, revision + 1, [a.operation_uid, a.operation_uid])
    assert await revision_and_event_count(store) == before
    assert await queued_nums(store) == [1, 2]

    cancelled, new_revision = await cancel_many(store, revision + 1, [b.operation_uid, a.operation_uid])
    assert [o.state for o in cancelled] == [OperationState.CANCELLED] * 2
    assert new_revision == revision + 2
    assert await queued_nums(store) == []


@pytest.mark.asyncio
async def test_clear_queue(store):
    unchanged = await revision_and_event_count(store)
    assert await clear(store, 0) == QueueSnapshot(0, ())
    assert await revision_and_event_count(store) == unchanged

    _, revision = await submit_many(store, 0, [1, 2, 3])
    cleared = await clear(store, revision)
    assert cleared == QueueSnapshot(revision + 1, ())
    events = (await store.events_after(0))[-3:]
    assert [(e.event_type, e.queue_revision) for e in events] == [
        (EventType.OPERATION_CANCELLED, revision + 1)
    ] * 3


@pytest.mark.asyncio
async def test_emptying_the_queue_completes_an_idle_execution(store):
    _, revision = await submit_many(store, 0, [1, 2])
    execution, _ = await start(store, revision)
    attempt, _, _ = await claimed(store)
    _, revision = await finish(store, attempt.attempt_uid)

    await clear(store, revision)
    final = await store.read(lambda tx: tx.queue_execution(execution.queue_execution_uid))
    assert final.state is QueueExecutionState.COMPLETED
