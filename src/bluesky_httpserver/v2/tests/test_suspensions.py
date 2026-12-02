import pytest

from bluesky_httpserver.v2.store import (
    AlreadySuspended,
    EventType,
    ProposalState,
    SelfSuspension,
    SuspensionKind,
    SuspensionNotFound,
)

from .conftest import CLIENT, propose, revision_and_event_count

PRINCIPAL, CLIENT_KIND = SuspensionKind.PRINCIPAL, SuspensionKind.CLIENT


async def suspend(store, kind, subject, note="misbehaving", *, principal="admin", client_id=CLIENT):
    return await store.write(
        lambda tx: tx.suspend(principal=principal, client_id=client_id, kind=kind, subject=subject, note=note)
    )


async def lift(store, kind, subject):
    await store.write(
        lambda tx: tx.lift_suspension(principal="admin", client_id=CLIENT, kind=kind, subject=subject)
    )


async def suspension_of(store, principal, client_id):
    return await store.read(lambda tx: tx.suspension_of(principal, client_id))


@pytest.mark.asyncio
async def test_suspend_and_lift(store, clock):
    proposal = await propose(store)
    revision, count = await revision_and_event_count(store)

    record = await suspend(store, PRINCIPAL, "bob")
    assert (record.kind, record.subject, record.note) == (PRINCIPAL, "bob", "misbehaving")
    assert (record.suspended_by, record.suspended_via, record.suspended_at) == ("admin", CLIENT, clock.now)
    clock.advance(1)
    agent = await suspend(store, CLIENT_KIND, "agent")
    assert await store.read(lambda tx: tx.suspensions()) == [record, agent]

    event = (await store.events_after(0))[-2]
    assert (event.event_type, event.actor_id, event.queue_revision) == (
        EventType.ACCESS_SUSPENDED,
        "admin",
        revision,
    )
    assert event.payload == {"kind": "principal", "subject": "bob", "note": "misbehaving"}

    await lift(store, PRINCIPAL, "bob")
    event = (await store.events_after(0))[-1]
    assert (event.event_type, event.payload) == (
        EventType.ACCESS_RESTORED,
        {"kind": "principal", "subject": "bob"},
    )
    assert await store.read(lambda tx: tx.suspensions()) == [agent]

    # Access changes leave the queue revision, control and pending proposals as they are.
    assert await revision_and_event_count(store) == (revision, count + 3)
    assert (await store.read(lambda tx: tx.control())).holder == "alice"
    assert (await store.read(lambda tx: tx.proposal(proposal.proposal_uid))).state is ProposalState.PENDING


@pytest.mark.asyncio
async def test_refused_suspensions_write_nothing(store):
    await suspend(store, PRINCIPAL, "bob")
    before = await revision_and_event_count(store)
    with pytest.raises(AlreadySuspended):
        await suspend(store, PRINCIPAL, "bob")
    with pytest.raises(SelfSuspension):
        await suspend(store, PRINCIPAL, "admin")
    with pytest.raises(SelfSuspension):
        await suspend(store, CLIENT_KIND, CLIENT)
    with pytest.raises(ValueError, match="blank"):
        await suspend(store, PRINCIPAL, "carol", note=" ")
    with pytest.raises(SuspensionNotFound):
        await lift(store, CLIENT_KIND, "bob")
    assert await revision_and_event_count(store) == before


@pytest.mark.asyncio
async def test_suspension_of_finds_the_identity_before_the_client(store):
    assert await suspension_of(store, "bob", "agent") is None
    agent = await suspend(store, CLIENT_KIND, "agent")
    assert await suspension_of(store, "bob", "agent") == agent
    assert await suspension_of(store, "bob", CLIENT) is None
    bob = await suspend(store, PRINCIPAL, "bob")
    assert await suspension_of(store, "bob", "agent") == bob
    assert await suspension_of(store, "carol", "agent") == agent
    # A principal named like a client, or the reverse, is not suspended by it.
    assert await suspension_of(store, "agent", "bob") is None
