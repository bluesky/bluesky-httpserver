from __future__ import annotations

import pytest

from bluesky_httpserver.v2.store import (
    AttemptEnding,
    AttemptNotPaused,
    AttemptRecord,
    ControlRequired,
    EndAction,
    EventType,
    FailurePolicy,
    InvalidAttemptTransition,
    PauseOption,
    QueueExecutionState,
    Store,
)

from .conftest import CLIENT, claimed, finish, mark_running, revision_and_event_count, start, submit


async def running(store: Store, count: int = 1) -> tuple[AttemptRecord, str]:
    """Queue ``count`` operations under ``continue_on_failure``, start, and run the first one."""
    revision = 0
    for _ in range(count):
        _, revision = await submit(store, revision)
    execution, _ = await start(store, revision, FailurePolicy.CONTINUE_ON_FAILURE)
    attempt, _, _ = await claimed(store)
    attempt, _ = await mark_running(store, attempt.attempt_uid)
    return attempt, execution.queue_execution_uid


async def pause(store: Store, uid: str, option: PauseOption = PauseOption.DEFERRED) -> tuple[AttemptRecord, int]:
    return await store.write(
        lambda tx: tx.request_pause(principal="bob", client_id=CLIENT, attempt_uid=uid, option=option)
    )


async def resume(store: Store, uid: str, principal: str = "alice") -> tuple[AttemptRecord, int]:
    return await store.write(lambda tx: tx.request_resume(principal=principal, client_id=CLIENT, attempt_uid=uid))


async def end(store: Store, uid: str, action: EndAction) -> tuple[AttemptRecord, int]:
    return await store.write(
        lambda tx: tx.request_end(principal="bob", client_id=CLIENT, attempt_uid=uid, action=action)
    )


async def paused(store: Store, uid: str) -> AttemptRecord:
    return (await store.write(lambda tx: tx.mark_attempt_paused(attempt_uid=uid)))[0]


async def resumed(store: Store, uid: str) -> AttemptRecord:
    return (await store.write(lambda tx: tx.mark_attempt_resumed(attempt_uid=uid)))[0]


@pytest.mark.asyncio
async def test_a_pause_escalates_and_is_never_weakened(store, clock):
    attempt, _ = await running(store)
    uid = attempt.attempt_uid
    revision, count = await revision_and_event_count(store)

    deferred, new_revision = await pause(store, uid)
    assert (deferred.pause_requested, deferred.pause_requested_at, new_revision) == (
        PauseOption.DEFERRED,
        clock.now,
        revision + 1,
    )
    clock.advance(1)
    assert await pause(store, uid) == (deferred, new_revision)
    immediate, newer_revision = await pause(store, uid, PauseOption.IMMEDIATE)
    assert (immediate.pause_requested, immediate.pause_requested_at) == (PauseOption.IMMEDIATE, clock.now)
    assert await pause(store, uid) == (immediate, newer_revision)

    events = (await store.events_after(0))[count:]
    assert [(e.event_type, e.actor_id, e.payload) for e in events] == [
        (EventType.OPERATION_PAUSE_REQUESTED, "bob", {"option": "deferred"}),
        (EventType.OPERATION_PAUSE_REQUESTED, "bob", {"option": "immediate"}),
    ]


@pytest.mark.asyncio
async def test_resume_needs_control_and_a_landed_pause(store):
    attempt, _ = await running(store)
    uid = attempt.attempt_uid
    await pause(store, uid)
    with pytest.raises(AttemptNotPaused):
        await resume(store, uid)

    landed = await paused(store, uid)
    assert landed.paused_at is not None
    assert await paused(store, uid) == landed
    with pytest.raises(ControlRequired):
        await resume(store, uid, principal="bob")
    resuming, revision = await resume(store, uid)
    assert (resuming.pause_requested, resuming.resume_requested_at) == (None, landed.paused_at)
    assert await resume(store, uid) == (resuming, revision)
    assert (await store.events_after(0))[-1].event_type is EventType.OPERATION_RESUME_REQUESTED


@pytest.mark.asyncio
async def test_an_end_needs_a_landed_pause_and_cannot_change(store):
    attempt, _ = await running(store)
    uid = attempt.attempt_uid
    with pytest.raises(AttemptNotPaused):
        await end(store, uid, EndAction.STOP)
    await pause(store, uid)
    await paused(store, uid)

    ending, revision = await end(store, uid, EndAction.STOP)
    assert ending.end_requested is EndAction.STOP
    last = (await store.events_after(0))[-1]
    assert (last.event_type, last.payload) == (EventType.OPERATION_END_REQUESTED, {"action": "stop"})
    assert await end(store, uid, EndAction.STOP) == (ending, revision)
    with pytest.raises(AttemptEnding, match="already being ended by stop"):
        await end(store, uid, EndAction.HALT)
    with pytest.raises(AttemptEnding):
        await resume(store, uid)


@pytest.mark.asyncio
async def test_a_resume_satisfies_only_the_pauses_asked_for_before_the_plan_paused(store, clock):
    attempt, _ = await running(store)
    uid = attempt.attempt_uid
    await pause(store, uid)
    clock.advance(1)
    await paused(store, uid)
    clock.advance(1)
    after, _ = await pause(store, uid, PauseOption.IMMEDIATE)
    clock.advance(1)
    still = await resumed(store, uid)
    assert (still.paused_at, still.pause_requested, still.pause_requested_at) == (
        None,
        PauseOption.IMMEDIATE,
        after.pause_requested_at,
    )
    assert (await store.events_after(0))[-1].event_type is EventType.OPERATION_RESUMED

    await paused(store, uid)
    clock.advance(1)
    cleared = await resumed(store, uid)
    assert (cleared.paused_at, cleared.pause_requested, cleared.pause_requested_at) == (None, None, None)


@pytest.mark.asyncio
async def test_only_a_running_attempt_can_be_marked_paused(store):
    _, revision = await submit(store, 0)
    await start(store, revision)
    attempt, _, _ = await claimed(store)
    with pytest.raises(InvalidAttemptTransition):
        await paused(store, attempt.attempt_uid)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "execution_state"),
    [(None, QueueExecutionState.RUNNING), (EndAction.STOP, QueueExecutionState.STOPPED)],
)
async def test_a_pause_alone_does_not_stop_the_execution(store, action, execution_state):
    attempt, x = await running(store, count=2)
    uid = attempt.attempt_uid
    await pause(store, uid)
    await paused(store, uid)
    if action is not None:
        await end(store, uid, action)
    await finish(store, uid)
    assert (await store.read(lambda tx: tx.queue_execution(x))).state is execution_state
