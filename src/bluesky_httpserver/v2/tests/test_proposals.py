import pytest

from bluesky_httpserver.v2.store import (
    ControlRequired,
    EventType,
    NotProposer,
    OperationState,
    ProposalNotFound,
    ProposalNotPending,
    ProposalState,
    ProposedOperation,
    StaleProposal,
    StaleRevision,
)

from .conftest import (
    CLIENT,
    approve,
    claim,
    claimed,
    finish,
    propose,
    revision_and_event_count,
    start,
    submit,
)

COUNT_3 = ProposedOperation("demo.count", "1", {"num": 3}, "0" * 64)


async def revise(store, proposal_uid, version, *, principal="bob", note="better", operations=(COUNT_3,)):
    return await store.write(
        lambda tx: tx.revise_proposal(
            principal=principal,
            client_id="agent",
            proposal_uid=proposal_uid,
            version=version,
            note=note,
            operations=operations,
        )
    )


async def withdraw(store, proposal_uid, version=1, *, principal="bob"):
    return await store.write(
        lambda tx: tx.withdraw_proposal(
            principal=principal, client_id=CLIENT, proposal_uid=proposal_uid, version=version
        )
    )


async def reject(store, proposal_uid, version=1, note="not now", *, principal="alice"):
    return await store.write(
        lambda tx: tx.reject_proposal(
            principal=principal, client_id=CLIENT, proposal_uid=proposal_uid, version=version, note=note
        )
    )


async def last_event(store):
    return (await store.events_after(0))[-1]


@pytest.mark.asyncio
async def test_proposing_leaves_the_queue_alone(store):
    revision, count = await revision_and_event_count(store)
    proposal = await propose(store)
    assert (proposal.state, proposal.version, proposal.note) == (ProposalState.PENDING, 1, "why")
    assert (proposal.proposed_by, proposal.proposed_via) == ("bob", CLIENT)
    assert [operation.parameters for operation in proposal.operations] == [{"num": 1}, {"num": 2}]
    assert (proposal.decided_by, proposal.decision_note, proposal.operation_uids) == (None, None, None)
    assert await store.read(lambda tx: tx.proposal(proposal.proposal_uid)) == proposal

    snapshot = await store.read(lambda tx: tx.queue())
    assert (snapshot.revision, snapshot.pending) == (revision, ())
    assert await revision_and_event_count(store) == (revision, count + 1)
    event = await last_event(store)
    assert (event.event_type, event.actor_id, event.proposal_uid, event.queue_revision) == (
        EventType.PROPOSAL_SUBMITTED,
        "bob",
        proposal.proposal_uid,
        revision,
    )
    assert event.payload == {
        "version": 1,
        "note": "why",
        "operations": [
            {
                "operation_id": "demo.count",
                "operation_version": "1",
                "parameters": {"num": n},
                "descriptor_sha256": "0" * 64,
            }
            for n in (1, 2)
        ],
    }

    with pytest.raises(ProposalNotFound):
        await store.read(lambda tx: tx.proposal("no-such-proposal"))


@pytest.mark.asyncio
async def test_proposals_are_listed_newest_first_by_state(store, clock):
    first = await propose(store)
    clock.advance(1)
    second = await propose(store)
    clock.advance(1)
    third = await propose(store)
    await withdraw(store, second.proposal_uid)

    pending = await store.read(lambda tx: tx.proposals())
    assert [p.proposal_uid for p in pending] == [third.proposal_uid, first.proposal_uid]
    assert [p.proposal_uid for p in await store.read(lambda tx: tx.proposals(limit=1))] == [third.proposal_uid]
    withdrawn = await store.read(lambda tx: tx.proposals(ProposalState.WITHDRAWN))
    assert [p.proposal_uid for p in withdrawn] == [second.proposal_uid]


@pytest.mark.asyncio
async def test_revise(store):
    proposal = await propose(store)
    revision, _ = await revision_and_event_count(store)
    revised = await revise(store, proposal.proposal_uid, 1)
    assert (revised.version, revised.note, revised.operations) == (2, "better", (COUNT_3,))
    assert (revised.proposed_by, revised.proposed_via) == ("bob", "agent")
    assert revised.created_at == proposal.created_at
    event = await last_event(store)
    assert (event.event_type, event.queue_revision) == (EventType.PROPOSAL_REVISED, revision)
    assert (event.payload["version"], event.payload["note"]) == (2, "better")

    before = await revision_and_event_count(store)
    with pytest.raises(StaleProposal) as stale:
        await revise(store, proposal.proposal_uid, 1)
    assert (stale.value.expected, stale.value.current) == (1, 2)
    with pytest.raises(NotProposer):
        await revise(store, proposal.proposal_uid, 2, principal="alice")
    assert await revision_and_event_count(store) == before

    await approve(store, revision, proposal.proposal_uid, 2)
    with pytest.raises(ProposalNotPending) as not_pending:
        await revise(store, proposal.proposal_uid, 2)
    assert not_pending.value.state is ProposalState.APPROVED


@pytest.mark.asyncio
async def test_withdraw(store):
    proposal = await propose(store)
    with pytest.raises(NotProposer):
        await withdraw(store, proposal.proposal_uid, principal="alice")
    withdrawn = await withdraw(store, proposal.proposal_uid)
    assert withdrawn.state is ProposalState.WITHDRAWN
    assert withdrawn.decided_by is None
    event = await last_event(store)
    assert (event.event_type, event.payload) == (EventType.PROPOSAL_WITHDRAWN, {"version": 1})

    with pytest.raises(ProposalNotPending):
        await withdraw(store, proposal.proposal_uid)
    with pytest.raises(ProposalNotPending):
        await approve(store, 0, proposal.proposal_uid)


@pytest.mark.asyncio
async def test_reject_needs_control_and_a_note(store):
    proposal = await propose(store)
    before = await revision_and_event_count(store)
    with pytest.raises(ControlRequired):
        await reject(store, proposal.proposal_uid, principal="carol")
    with pytest.raises(ValueError, match="blank"):
        await reject(store, proposal.proposal_uid, note="  ")
    with pytest.raises(StaleProposal):
        await reject(store, proposal.proposal_uid, version=2)
    assert await revision_and_event_count(store) == before

    rejected = await reject(store, proposal.proposal_uid)
    assert (rejected.state, rejected.decided_by, rejected.decided_via) == (ProposalState.REJECTED, "alice", CLIENT)
    assert (rejected.decision_note, rejected.operation_uids) == ("not now", None)
    event = await last_event(store)
    assert (event.event_type, event.payload) == (EventType.PROPOSAL_REJECTED, {"version": 1, "note": "not now"})
    assert (await store.read(lambda tx: tx.queue())).revision == before[0]


@pytest.mark.asyncio
async def test_approve_appends_the_operations_in_order(store):
    direct, revision = await submit(store, 0)
    proposal = await propose(store, client_id="agent")
    _, count = await revision_and_event_count(store)

    approved, new_revision = await approve(store, revision, proposal.proposal_uid)
    assert new_revision == revision + 1
    assert (approved.state, approved.decided_by, approved.decided_via) == (ProposalState.APPROVED, "alice", CLIENT)
    assert approved.decision_note is None
    assert approved.operation_uids is not None

    snapshot = await store.read(lambda tx: tx.queue())
    assert snapshot.revision == new_revision
    assert [operation.operation_uid for operation in snapshot.pending] == [
        direct.operation_uid,
        *approved.operation_uids,
    ]
    queued = snapshot.pending[1:]
    assert [operation.parameters for operation in queued] == [{"num": 1}, {"num": 2}]
    assert {(o.submitted_by, o.submitted_via, o.proposal_uid) for o in queued} == {
        ("alice", CLIENT, proposal.proposal_uid)
    }
    assert direct.proposal_uid is None

    events = (await store.events_after(0))[count:]
    assert [(e.event_type, e.operation_uid) for e in events] == [
        (EventType.PROPOSAL_APPROVED, None),
        *((EventType.OPERATION_SUBMITTED, uid) for uid in approved.operation_uids),
    ]
    assert {(e.queue_revision, e.proposal_uid, e.actor_id) for e in events} == {
        (new_revision, proposal.proposal_uid, "alice")
    }
    assert events[0].payload == {"version": 1, "operation_uids": list(approved.operation_uids)}
    assert events[1].payload["proposal_uid"] == proposal.proposal_uid


@pytest.mark.asyncio
async def test_a_refused_approval_writes_nothing(store):
    proposal = await propose(store)
    await revise(store, proposal.proposal_uid, 1)
    before = await revision_and_event_count(store)
    with pytest.raises(StaleProposal):
        await approve(store, 0, proposal.proposal_uid, 1)
    with pytest.raises(StaleRevision):
        await approve(store, 5, proposal.proposal_uid, 2)
    with pytest.raises(ControlRequired):
        await approve(store, 0, proposal.proposal_uid, 2, principal="carol")

    def refuse(operations):
        raise RuntimeError("the catalog refused it")

    with pytest.raises(RuntimeError, match="refused"):
        await store.write(
            lambda tx: tx.approve_proposal(
                principal="alice",
                client_id=CLIENT,
                expected_revision=0,
                proposal_uid=proposal.proposal_uid,
                version=2,
                validate=refuse,
            )
        )
    assert await revision_and_event_count(store) == before
    assert (await store.read(lambda tx: tx.proposal(proposal.proposal_uid))).state is ProposalState.PENDING
    assert (await store.read(lambda tx: tx.queue())).pending == ()


@pytest.mark.asyncio
async def test_operations_approved_while_running_run_in_turn(store):
    first, revision = await submit(store, 0)
    execution, revision = await start(store, revision)
    attempt, _, revision = await claimed(store)
    proposal = await propose(store)
    approved, _ = await approve(store, revision, proposal.proposal_uid)
    assert approved.operation_uids is not None
    submitted = [e for e in await store.events_after(0) if e.proposal_uid and e.operation_uid]
    assert {e.queue_execution_uid for e in submitted} == {execution.queue_execution_uid}

    ran = [first.operation_uid]
    await finish(store, attempt.attempt_uid)
    while (next_claim := await claim(store)) is not None:
        attempt, operation, _ = next_claim
        ran.append(operation.operation_uid)
        await finish(store, attempt.attempt_uid)
    assert ran == [first.operation_uid, *approved.operation_uids]
    states = {(await store.read(lambda tx, uid=uid: tx.operation(uid))).state for uid in approved.operation_uids}
    assert states == {OperationState.SUCCEEDED}
