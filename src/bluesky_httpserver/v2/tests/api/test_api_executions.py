from __future__ import annotations

import httpx
import pytest

from ..conftest import CLIENT, claimed
from .conftest import headers, new_key, queue, submit

EXECUTIONS = "/api/v2/queue-executions"


async def start(client: httpx.AsyncClient, revision: int, *, token: str = "alice") -> httpx.Response:
    return await client.post(EXECUTIONS, json={}, headers=headers(token, if_match=revision, key=new_key()))


async def stop(
    client: httpx.AsyncClient, queue_execution_uid: str, revision: int, *, token: str = "alice"
) -> httpx.Response:
    return await client.post(
        f"{EXECUTIONS}/{queue_execution_uid}/stop", headers=headers(token, if_match=revision, key=new_key())
    )


@pytest.mark.asyncio
async def test_start_guards(client):
    empty = await start(client, 0)
    assert empty.status_code == 409
    assert empty.json()["error"]["code"] == "queue_empty"

    await submit(client, 0)
    await submit(client, 1)
    started = await start(client, 2)
    assert started.status_code == 201
    assert (started.json()["state"], started.json()["policy"]) == ("running", "stop_on_failure")
    assert started.headers["ETag"] == '"qrev-3"'

    second = await start(client, 3)
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "execution_active"


@pytest.mark.asyncio
async def test_start_requires_operate_role(client):
    assert (await submit(client, 0)).status_code == 201
    response = await start(client, 1, token="bob")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "insufficient_role"
    assert response.json()["error"]["details"]["required_role"] == "QueueServer.Operate"


@pytest.mark.asyncio
async def test_an_agent_acting_for_an_operator_only_proposes(client):
    # The agent's token names alice as the caller, but its client caps it at the Propose role.
    refused = await submit(client, 0, token="agent-for-alice")
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "insufficient_role")
    proposed = await client.post(
        "/api/v2/proposals",
        json={
            "note": "count once",
            "operations": [{"operation_id": "demo.count", "operation_version": "1", "parameters": {"num": 1}}],
        },
        headers=headers("agent-for-alice", key=new_key()),
    )
    assert proposed.status_code == 201
    assert (proposed.json()["proposed_by"], proposed.json()["proposed_via"]) == ("alice", "agent")
    approved = await client.post(
        f"/api/v2/proposals/{proposed.json()['proposal_uid']}/approve",
        json={"version": 1},
        headers=headers("alice", if_match=0, key=new_key()),
    )
    assert approved.status_code == 200
    assert (await start(client, 1)).status_code == 201
    events = (await client.get("/api/v2/events", headers=headers("reader"))).json()["events"]
    assert [(e["event_type"], e["actor_id"], e["client_id"]) for e in events] == [
        ("control.claimed", "alice", CLIENT),
        ("proposal.submitted", "alice", "agent"),
        ("proposal.approved", "alice", CLIENT),
        ("operation.submitted", "alice", CLIENT),
        ("queue_execution.started", "alice", CLIENT),
    ]


@pytest.mark.asyncio
async def test_claim_between_read_and_write_then_stop(client, store):
    await submit(client, 0)
    b = (await submit(client, 1)).json()["operation_uid"]
    queue_execution_uid = (await start(client, 2)).json()["queue_execution_uid"]
    assert (await queue(client)).headers["ETag"] == '"qrev-3"'

    attempt, _, _ = await claimed(store)
    stale = await client.delete(f"/api/v2/operations/{b}", headers=headers("alice", if_match=3, key=new_key()))
    assert stale.status_code == 412
    assert stale.headers["ETag"] == '"qrev-4"'

    current = await client.get(f"/api/v2/attempts/{attempt.attempt_uid}", headers=headers("reader"))
    assert current.status_code == 200
    assert current.json()["state"] == "claimed"
    assert current.headers["ETag"] == '"qrev-4"'

    # Carol has the Operate role but not control, which alice holds: a stop needs only the role.
    stopping = await stop(client, queue_execution_uid, 4, token="carol")
    assert stopping.status_code == 200
    assert stopping.json()["state"] == "stopping"
    again = await stop(client, queue_execution_uid, 5)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "execution_not_running"
    execution = await client.get(f"{EXECUTIONS}/{queue_execution_uid}", headers=headers("reader"))
    assert execution.json()["state"] == "stopping"


@pytest.mark.asyncio
async def test_running_attempt_shows_its_runs(client, relay, worker):
    await submit(client, 0)
    await start(client, 1)
    await worker.step()
    ((item, _, _),) = relay.executed
    attempt = f"/api/v2/attempts/{item['meta']['attempt_uid']}"

    relay.open_run("run-a")
    await worker.step()
    running = (await client.get(attempt, headers=headers("reader"))).json()
    assert (running["state"], running["current_run_uids"]) == ("running", ["run-a"])

    relay.finish_running("completed", run_uids=["run-a"])
    await worker.step()
    finished = (await client.get(attempt, headers=headers("reader"))).json()
    assert (finished["state"], finished["current_run_uids"]) == ("succeeded", None)


@pytest.mark.asyncio
async def test_failed_attempt_shows_its_traceback(client, relay, worker):
    await submit(client, 0)
    await start(client, 1)
    await worker.step()
    ((item, _, _),) = relay.executed
    traceback = "Traceback (most recent call last):\n  ...\nValueError: boom\n"
    relay.finish_running("failed", "boom", traceback=traceback)
    await worker.step()
    failed = (
        await client.get(f"/api/v2/attempts/{item['meta']['attempt_uid']}", headers=headers("reader"))
    ).json()
    assert (failed["state"], failed["diagnostic"], failed["traceback"]) == ("failed", "boom", traceback)


@pytest.mark.asyncio
async def test_an_open_execution_and_a_cancelled_stop(client, worker):
    started = await client.post(
        EXECUTIONS, json={"keep_open": True}, headers=headers("alice", if_match=0, key=new_key())
    )
    assert (started.status_code, started.json()["keep_open"], started.json()["state"]) == (201, True, "running")
    x = started.json()["queue_execution_uid"]
    await submit(client, 1)
    await worker.step()  # claims and runs it: revisions 3 and 4
    assert (await stop(client, x, 4)).json()["state"] == "stopping"

    cancel = f"{EXECUTIONS}/{x}/stop/cancel"
    refused = await client.post(cancel, headers=headers("carol", if_match=5, key=new_key()))
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "control_required")
    cancelled = await client.post(cancel, headers=headers("alice", if_match=5, key=new_key()))
    assert (cancelled.status_code, cancelled.json()["state"], cancelled.headers["ETag"]) == (
        200,
        "running",
        '"qrev-6"',
    )
    again = await client.post(cancel, headers=headers("alice", if_match=6, key=new_key()))
    assert (again.status_code, again.json()["error"]["code"]) == (409, "execution_not_stopping")
