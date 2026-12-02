from __future__ import annotations

import httpx
import pytest

from .conftest import headers, new_key, submit

WORKER = "/api/v2/worker"


def error(response: httpx.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


@pytest.mark.asyncio
async def test_hold_the_worker_closed_then_reopen_it(client):
    assert error(await client.post(f"{WORKER}/close", headers=headers("carol", key=new_key()))) == (
        403,
        "control_required",
    )
    closed = await client.post(f"{WORKER}/close", headers=headers("alice", key=new_key()))
    assert (closed.status_code, closed.json()) == (200, {"held_closed": True, "destroy_requested_at": None})
    assert (await client.get(WORKER, headers=headers("reader"))).json()["held_closed"] is True

    assert (await submit(client, 0)).status_code == 201
    start = await client.post(
        "/api/v2/queue-executions", json={}, headers=headers("alice", if_match=1, key=new_key())
    )
    assert error(start) == (409, "worker_closed")

    opened = await client.post(f"{WORKER}/open", headers=headers("alice", key=new_key()))
    assert (opened.status_code, opened.json()["held_closed"]) == (200, False)


@pytest.mark.asyncio
async def test_destroy_the_worker(client):
    blank = await client.post(f"{WORKER}/destroy", json={"note": " "}, headers=headers("carol", key=new_key()))
    assert error(blank) == (422, "invalid_request")
    proposer = await client.post(f"{WORKER}/destroy", json={"note": "hung"}, headers=headers("bob", key=new_key()))
    assert error(proposer) == (403, "insufficient_role")

    # Carol has the Operate role but not control: a destroy needs only the role.
    destroyed = await client.post(
        f"{WORKER}/destroy", json={"note": "hung"}, headers=headers("carol", key=new_key())
    )
    assert destroyed.status_code == 202
    assert destroyed.json()["destroy_requested_at"].endswith("Z")
    events = (await client.get("/api/v2/events", headers=headers("reader"))).json()["events"]
    assert (events[-1]["event_type"], events[-1]["payload"]) == ("worker.destroy_requested", {"note": "hung"})
