from __future__ import annotations

from collections.abc import Collection

import pytest

from bluesky_httpserver.v2.store import OperationNotFound, OperationRecord, OperationState, Store

from .conftest import CLIENT, claimed, finish, start, submit


async def history(
    store: Store,
    *,
    states: Collection[OperationState] = (),
    submitted_by: str | None = None,
    before: str | None = None,
    limit: int = 100,
) -> list[OperationRecord]:
    return await store.read(
        lambda tx: tx.operations(states=states, submitted_by=submitted_by, before=before, limit=limit)
    )


@pytest.mark.asyncio
async def test_operations_newest_first_filtered_and_paged(store):
    first, _ = await submit(store, 0)
    second, _ = await submit(store, 1)
    await start(store, 2)
    attempt, _, _ = await claimed(store)
    _, revision = await finish(store, attempt.attempt_uid)
    await store.write(lambda tx: tx.take_control(principal="carol", client_id=CLIENT, note="my turn"))
    third, _ = await submit(store, revision, principal="carol")

    assert [o.operation_uid for o in await history(store)] == [
        third.operation_uid,
        second.operation_uid,
        first.operation_uid,
    ]
    (succeeded,) = await history(store, states={OperationState.SUCCEEDED})
    assert (succeeded.operation_uid, succeeded.attempt_uid) == (first.operation_uid, attempt.attempt_uid)
    queued = await history(store, states={OperationState.QUEUED, OperationState.FAILED})
    assert [(o.operation_uid, o.attempt_uid) for o in queued] == [
        (third.operation_uid, None),
        (second.operation_uid, None),
    ]
    assert [o.operation_uid for o in await history(store, submitted_by="carol")] == [third.operation_uid]
    assert [o.operation_uid for o in await history(store, submitted_by="alice")] == [
        second.operation_uid,
        first.operation_uid,
    ]

    (older,) = await history(store, before=third.operation_uid, limit=1)
    assert older.operation_uid == second.operation_uid
    assert [o.operation_uid for o in await history(store, before=second.operation_uid)] == [first.operation_uid]


@pytest.mark.asyncio
async def test_paging_from_an_unknown_operation_is_refused(store):
    await submit(store, 0)
    with pytest.raises(OperationNotFound):
        await history(store, before="nope")
