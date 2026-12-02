import pytest

from bluesky_httpserver.v2.store import ControlHeld, ControlRequired, EventType

from .conftest import (
    CLIENT,
    cancel,
    claim_control,
    reorder,
    replace,
    revision_and_event_count,
    start,
    submit,
)


async def claim(store, principal, client_id=CLIENT):
    return await store.write(lambda tx: tx.claim_control(principal=principal, client_id=client_id))


async def release(store, principal, client_id=CLIENT, control_uid=None):
    await store.write(
        lambda tx: tx.release_control(principal=principal, client_id=client_id, control_uid=control_uid)
    )


async def take(store, principal, note):
    return await store.write(lambda tx: tx.take_control(principal=principal, client_id=CLIENT, note=note))


async def current(store):
    return await store.read(lambda tx: tx.control())


@pytest.mark.asyncio
async def test_control_lifecycle(store):
    control = await current(store)
    assert control.holder == "alice"

    with pytest.raises(ControlHeld) as exc_info:
        await claim(store, "bob")
    assert (exc_info.value.holder, exc_info.value.acquired_at) == ("alice", control.acquired_at)

    before = await revision_and_event_count(store)
    assert await claim(store, "alice") == (control, False)
    assert await revision_and_event_count(store) == before

    with pytest.raises(ControlRequired):
        await release(store, "bob")

    await release(store, "alice")
    assert await current(store) is None
    bobs, claimed = await claim(store, "bob")
    assert claimed
    assert bobs.holder == "bob"
    assert bobs.control_uid != control.control_uid

    events = await store.events_after(0)
    assert [(event.event_type, event.actor_id) for event in events] == [
        (EventType.CONTROL_CLAIMED, "alice"),
        (EventType.CONTROL_RELEASED, "alice"),
        (EventType.CONTROL_CLAIMED, "bob"),
    ]
    assert [event.payload for event in events] == [
        {"control_uid": control.control_uid},
        {"control_uid": control.control_uid},
        {"control_uid": bobs.control_uid},
    ]


@pytest.mark.asyncio
async def test_control_does_not_expire(store, clock):
    control = await current(store)
    clock.advance(30 * 86400)
    assert await current(store) == control
    await submit(store, 0)


@pytest.mark.asyncio
async def test_take_records_the_previous_holder_and_the_note(store):
    control = await take(store, "bob", "alignment")
    assert control.holder == "bob"
    assert await current(store) == control
    event = (await store.events_after(0))[-1]
    assert (event.event_type, event.actor_id) == (EventType.CONTROL_TAKEN, "bob")
    assert event.payload == {"control_uid": control.control_uid, "previous_holder": "alice", "note": "alignment"}
    with pytest.raises(ControlRequired):
        await submit(store, 0)

    before = await revision_and_event_count(store)
    with pytest.raises(ValueError, match="blank"):
        await take(store, "carol", "  ")
    # Taking control one already holds changes nothing.
    assert await take(store, "bob", "again") == control
    assert await revision_and_event_count(store) == before


@pytest.mark.asyncio
async def test_take_while_nobody_holds_control_records_no_previous_holder(store):
    await release(store, "alice")
    control = await take(store, "bob", "maintenance")
    assert (await store.events_after(0))[-1].payload == {
        "control_uid": control.control_uid,
        "previous_holder": None,
        "note": "maintenance",
    }


@pytest.mark.asyncio
async def test_release_naming_an_ended_grant_leaves_the_newer_one(store):
    first = await current(store)
    await take(store, "bob", "alignment")
    second = await take(store, "alice", "back")
    before = await revision_and_event_count(store)
    with pytest.raises(ControlRequired):
        await release(store, "alice", control_uid=first.control_uid)
    assert await current(store) == second
    assert await revision_and_event_count(store) == before


@pytest.mark.asyncio
async def test_edits_need_the_callers_control(store):
    a, revision = await submit(store, 0)
    uid = a.operation_uid
    before = await revision_and_event_count(store)
    for edit in (
        lambda: submit(store, revision, principal="bob"),
        lambda: replace(store, revision, uid, principal="bob"),
        lambda: cancel(store, revision, uid, principal="bob"),
        lambda: reorder(store, revision, [uid], principal="bob"),
        lambda: start(store, revision, principal="bob"),
        # Control is checked before the revision.
        lambda: cancel(store, 99, uid, principal="bob"),
    ):
        with pytest.raises(ControlRequired):
            await edit()
        assert await revision_and_event_count(store) == before


@pytest.mark.asyncio
async def test_clients_of_a_principal_share_its_control(store):
    # The fixture's control was claimed by alice through CLIENT; an agent acting for her uses it as her own.
    operation, revision = await submit(store, 0, client_id="agent")
    assert (operation.submitted_by, operation.submitted_via) == ("alice", "agent")

    # Releasing ends control for every client acting as alice.
    await release(store, "alice", client_id="agent")
    with pytest.raises(ControlRequired):
        await submit(store, revision)

    events = await store.events_after(0)
    assert [(event.event_type, event.actor_id, event.client_id) for event in events] == [
        (EventType.CONTROL_CLAIMED, "alice", CLIENT),
        (EventType.OPERATION_SUBMITTED, "alice", "agent"),
        (EventType.CONTROL_RELEASED, "alice", "agent"),
    ]


@pytest.mark.asyncio
async def test_changes_of_control_do_not_bump_the_revision(store):
    _, revision = await submit(store, 0)
    await release(store, "alice")
    await claim_control(store, "bob")
    await take(store, "alice", "back")
    events = await store.events_after(0)
    assert (await store.read(lambda tx: tx.queue())).revision == revision
    assert [event.queue_revision for event in events if event.event_type.value.startswith("control.")] == [
        0,
        revision,
        revision,
        revision,
    ]
