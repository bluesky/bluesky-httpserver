from __future__ import annotations

import pytest

from bluesky_httpserver.v2.store import (
    AttemptState,
    ControlRequired,
    DispatchBlocked,
    EventType,
    ExecutionActive,
    Store,
    WorkerHeldClosed,
    WorkerRecord,
)

from .conftest import CLIENT, claimed, finish, revision_and_event_count, start, submit


async def close(store: Store, principal: str = "alice") -> WorkerRecord:
    return await store.write(lambda tx: tx.close_worker(principal=principal, client_id=CLIENT))


async def reopen(store: Store) -> WorkerRecord:
    return await store.write(lambda tx: tx.open_worker(principal="alice", client_id=CLIENT))


async def destroy(store: Store, note: str = "hung") -> WorkerRecord:
    return await store.write(lambda tx: tx.request_worker_destroy(principal="bob", client_id=CLIENT, note=note))


async def last_event_types(store: Store, count: int) -> list[EventType]:
    return [event.event_type for event in (await store.events_after(0))[count:]]


@pytest.mark.asyncio
async def test_holding_the_worker_closed_refuses_starts_until_reopened(store):
    _, revision = await submit(store, 0)
    before = await revision_and_event_count(store)
    with pytest.raises(ControlRequired):
        await close(store, principal="bob")

    assert await close(store) == WorkerRecord(held_closed=True, destroy_requested_at=None)
    assert await close(store) == WorkerRecord(held_closed=True, destroy_requested_at=None)
    with pytest.raises(WorkerHeldClosed):
        await start(store, revision)
    assert await reopen(store) == WorkerRecord(held_closed=False, destroy_requested_at=None)
    assert await reopen(store) == WorkerRecord(held_closed=False, destroy_requested_at=None)

    assert (await revision_and_event_count(store))[0] == before[0]
    assert await last_event_types(store, before[1]) == [
        EventType.WORKER_CLOSE_REQUESTED,
        EventType.WORKER_OPEN_REQUESTED,
    ]
    events = (await store.events_after(0))[before[1] :]
    assert {(e.actor_id, e.client_id, e.queue_revision) for e in events} == {("alice", CLIENT, revision)}
    await start(store, revision)


@pytest.mark.asyncio
async def test_the_worker_cannot_be_closed_while_a_queue_execution_is_active_or_blocked(store):
    _, revision = await submit(store, 0)
    await start(store, revision)
    with pytest.raises(ExecutionActive):
        await close(store)
    attempt, _, _ = await claimed(store)
    await finish(store, attempt.attempt_uid, AttemptState.UNKNOWN, "lost")
    with pytest.raises(DispatchBlocked):
        await close(store)
    assert not (await store.read(lambda tx: tx.worker())).held_closed


@pytest.mark.asyncio
async def test_a_destroy_is_asked_for_once_and_finished_once(store, clock):
    before = await revision_and_event_count(store)
    with pytest.raises(ValueError, match="must not be blank"):
        await destroy(store, note=" ")

    requested_at = clock.now
    requested = await destroy(store)
    assert requested == WorkerRecord(held_closed=False, destroy_requested_at=requested_at)
    clock.advance(1)
    assert await destroy(store, note="still hung") == requested
    (asked,) = (await store.events_after(0))[before[1] :]
    assert (asked.event_type, asked.actor_id, asked.payload) == (
        EventType.WORKER_DESTROY_REQUESTED,
        "bob",
        {"note": "hung"},
    )

    await store.write(lambda tx: tx.finish_worker_destroy(destroy_requested_at=requested_at - 1))
    assert (await store.read(lambda tx: tx.worker())) == requested
    await store.write(lambda tx: tx.finish_worker_destroy(destroy_requested_at=requested_at))
    assert (await store.read(lambda tx: tx.worker())).destroy_requested_at is None

    events = (await store.events_after(0))[before[1] :]
    destroyed = events[-1]
    assert (destroyed.event_type, destroyed.actor_kind.value, destroyed.actor_id, destroyed.client_id) == (
        EventType.WORKER_DESTROYED,
        "system",
        "worker-gateway",
        None,
    )
    assert len(events) == 2
    assert (await revision_and_event_count(store))[0] == before[0]
