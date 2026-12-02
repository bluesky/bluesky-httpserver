from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from typing import Any

import httpx
import pytest

from bluesky_httpserver.v2.api import Services
from bluesky_httpserver.v2.gateway import WorkerGateway
from bluesky_httpserver.v2.store import EventType, Store

from .conftest import headers, new_key, serving, started, submit

EXECUTIONS = "/api/v2/queue-executions"
ACKNOWLEDGE = "/api/v2/recovery/acknowledge"


async def start(client: httpx.AsyncClient, revision: int) -> httpx.Response:
    return await client.post(EXECUTIONS, json={}, headers=headers("alice", if_match=revision, key=new_key()))


async def attempt_request(client: httpx.AsyncClient, route: str, attempt_uid: str, token: str) -> httpx.Response:
    return await client.post(f"/api/v2/attempts/{attempt_uid}/{route}", headers=headers(token, key=new_key()))


async def acknowledge(client: httpx.AsyncClient, revision: int) -> httpx.Response:
    return await client.post(
        ACKNOWLEDGE, json={"note": "checked"}, headers=headers("alice", if_match=revision, key=new_key())
    )


async def events(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    return (await client.get("/api/v2/events", params={"limit": 1000}, headers=headers("reader"))).json()["events"]


async def current_revision(client: httpx.AsyncClient) -> int:
    etag = (await client.get("/api/v2/queue", headers=headers("reader"))).headers["ETag"]
    return int(etag.strip('"').removeprefix("qrev-"))


async def dispatched(client: httpx.AsyncClient, worker: WorkerGateway) -> str:
    """Queue one operation, start the queue and dispatch it; return the attempt uid."""
    assert (await submit(client, 0)).status_code == 201
    assert (await start(client, 1)).status_code == 201
    await worker.step()
    (claim,) = [e for e in await events(client) if e["event_type"] == "operation.claimed"]
    return claim["attempt_uid"]


async def block(client: httpx.AsyncClient, relay, worker: WorkerGateway) -> None:
    """Dispatch an operation, then make the manager run an item the controller did not send."""
    await dispatched(client, worker)
    relay.state = dataclasses.replace(relay.state, running_item_uid="item-foreign")
    await worker.step()


def error_code(response: httpx.Response) -> str:
    return response.json()["error"]["code"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("route", "option"), [("safe-stop", "deferred"), ("stop-now", "immediate")])
async def test_stop_attempt(client, relay, worker, route, option):
    a = await dispatched(client, worker)
    # Carol has the Operate role but not control, which alice holds: a stop needs only the role.
    response = await attempt_request(client, route, a, "carol")
    assert response.status_code == 202
    assert response.headers["ETag"]
    body = response.json()
    assert (body["pause_requested"], body["end_requested"]) == (option, "abort")
    assert body["end_requested_at"].endswith("Z")

    forbidden = await attempt_request(client, route, a, "bob")
    assert forbidden.status_code == 403
    assert error_code(forbidden) == "insufficient_role"
    assert forbidden.json()["error"]["details"]["required_role"] == "QueueServer.Operate"

    missing = await attempt_request(client, route, "no-such-attempt", "alice")
    assert (missing.status_code, error_code(missing)) == (404, "not_found")

    relay.finish_running("completed")
    await worker.step()
    ended = await attempt_request(client, route, a, "alice")
    assert (ended.status_code, error_code(ended)) == (409, "attempt_not_live")


@pytest.mark.asyncio
async def test_pause_resume_and_end(client, relay, worker):
    a = await dispatched(client, worker)
    relay.deferred_pause_lands = False
    pausing = await client.post(
        f"/api/v2/attempts/{a}/pause", json={"option": "deferred"}, headers=headers("carol", key=new_key())
    )
    assert (pausing.status_code, pausing.json()["pause_requested"]) == (202, "deferred")
    await worker.step()
    early = await attempt_request(client, "abort", a, "carol")
    assert (early.status_code, error_code(early)) == (409, "attempt_not_paused")

    escalated = await client.post(
        f"/api/v2/attempts/{a}/pause", json={"option": "immediate"}, headers=headers("carol", key=new_key())
    )
    assert escalated.json()["pause_requested"] == "immediate"
    await worker.step()
    await worker.step()
    ready = await client.get("/ready")
    assert (ready.status_code, ready.json()["dispatch"]) == (503, "paused")

    refused = await attempt_request(client, "resume", a, "carol")
    assert (refused.status_code, error_code(refused)) == (403, "control_required")
    resuming = await attempt_request(client, "resume", a, "alice")
    assert (resuming.status_code, resuming.json()["pause_requested"]) == (202, None)
    assert resuming.json()["resume_requested_at"].endswith("Z")

    # An end asked for before the resume is sent supersedes it, and stands.
    stopping = await attempt_request(client, "stop", a, "carol")
    assert (stopping.status_code, stopping.json()["end_requested"]) == (202, "stop")
    assert stopping.json()["resume_requested_at"] is None
    for route in ("resume", "halt"):
        ending = await attempt_request(client, route, a, "alice")
        assert (ending.status_code, error_code(ending)) == (409, "attempt_ending")
    await worker.step()
    await worker.step()
    stopped = (await client.get(f"/api/v2/attempts/{a}", headers=headers("reader"))).json()
    assert stopped["state"] == "succeeded"
    assert (await client.get("/ready")).json()["dispatch"] == "open"


@pytest.mark.asyncio
async def test_active_execution(client, relay, worker):
    async def active() -> dict[str, Any]:
        response = await client.get("/api/v2/active-execution", headers=headers("reader"))
        assert response.status_code == 200
        assert response.headers["ETag"]
        return response.json()

    assert await active() == {"queue_execution": None, "live_attempt": None}
    a = await dispatched(client, worker)
    relay.open_run("run-a")
    await worker.step()
    running = await active()
    execution, attempt = running["queue_execution"], running["live_attempt"]
    assert execution["state"] == "running"
    assert (attempt["attempt_uid"], attempt["state"], attempt["current_run_uids"]) == (a, "running", ["run-a"])
    assert attempt["queue_execution_uid"] == execution["queue_execution_uid"]

    relay.finish_running("completed", run_uids=["run-a"])
    await worker.step()
    assert await active() == {"queue_execution": None, "live_attempt": None}


@pytest.mark.asyncio
async def test_acknowledge_recovery(client, relay, worker):
    nothing = await acknowledge(client, 0)
    assert (nothing.status_code, error_code(nothing)) == (409, "not_blocked")

    await block(client, relay, worker)
    revision = await current_revision(client)
    refused = await acknowledge(client, revision)
    assert (refused.status_code, error_code(refused)) == (409, "no_fence_evidence")
    started = await start(client, revision)
    assert (started.status_code, error_code(started)) == (409, "dispatch_blocked")

    relay.state = dataclasses.replace(relay.state, manager_state="idle", running_item_uid=None)
    await worker.step()
    acknowledged = await acknowledge(client, await current_revision(client))
    assert acknowledged.status_code == 200
    assert acknowledged.json()["state"] == "stopped"
    assert [e["event_type"] for e in await events(client)][-2:] == ["worker.fenced", "queue_execution.stopped"]


@pytest.mark.asyncio
async def test_ready(client, relay, worker):
    response = await client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {
        "ready": True,
        "worker": "reachable",
        "environment": "present",
        "catalog": "compatible",
        "dispatch": "open",
    }

    await block(client, relay, worker)
    blocked = await client.get("/ready")
    assert (blocked.status_code, blocked.json()["dispatch"]) == (503, "blocked")

    relay.reachable = False
    await worker.step()
    unreachable = await client.get("/ready")
    assert (unreachable.status_code, unreachable.json()["worker"]) == (503, "unreachable")


@pytest.mark.asyncio
async def test_catalog_unavailable_before_the_first_step(store, authenticator, gateway):
    async with started(serving(Services(store, authenticator, gateway))) as client:
        response = await client.get("/api/v2/catalog", headers=headers("reader"))
        assert (response.status_code, error_code(response)) == (503, "catalog_unavailable")
        ready = await client.get("/ready")
        assert (ready.status_code, ready.json()["catalog"]) == (503, "unavailable")


async def wait_for(store: Store, event_type: EventType) -> None:
    cursor = 0
    async with asyncio.timeout(5):
        while True:
            for event in await store.events_after(cursor):
                if event.event_type is event_type:
                    return
                cursor = event.event_id
            await store.wait_for_event(cursor)


@pytest.mark.asyncio
async def test_queue_runs_end_to_end(store, relay, authenticator):
    gateway = WorkerGateway(store=store, relay=relay, user_group="primary", poll_seconds=0.01)
    task = asyncio.create_task(gateway.run())
    try:
        async with started(serving(Services(store, authenticator, gateway))) as client:
            async with asyncio.timeout(5):
                while (await client.get("/ready")).status_code != 200:
                    await asyncio.sleep(0.01)
            submitted = await client.post(
                "/api/v2/operations",
                json={
                    "operation_id": "demo.count",
                    "operation_version": "1",
                    "parameters": {"num": 2, "detectors": ["secondary"]},
                },
                headers=headers("alice", if_match=0, key=new_key()),
            )
            assert submitted.status_code == 201
            assert (await start(client, 1)).status_code == 201

            await wait_for(store, EventType.OPERATION_RUNNING)
            assert relay.executed[0][0]["kwargs"] == {"num": 2, "detectors": ["det2"]}
            relay.finish_running("completed")
            await wait_for(store, EventType.QUEUE_EXECUTION_COMPLETED)
            (claim,) = [e for e in await events(client) if e["event_type"] == "operation.claimed"]
            attempt = await client.get(f"/api/v2/attempts/{claim['attempt_uid']}", headers=headers("reader"))
            assert attempt.json()["state"] == "succeeded"
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
