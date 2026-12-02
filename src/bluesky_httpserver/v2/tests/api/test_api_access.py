from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import httpx
import pytest

from ..conftest import CLIENT
from .conftest import headers, new_key

SUSPENSIONS = "/api/v2/suspensions"


async def suspend(
    client: httpx.AsyncClient, kind: str, subject: str, *, token: str = "admin", note: str = "misbehaving"
) -> httpx.Response:
    body = {"kind": kind, "subject": subject, "note": note}
    return await client.post(SUSPENSIONS, json=body, headers=headers(token, key=new_key()))


async def lift(client: httpx.AsyncClient, kind: str, subject: str) -> httpx.Response:
    body = {"kind": kind, "subject": subject}
    return await client.post(f"{SUSPENSIONS}/lift", json=body, headers=headers("admin", key=new_key()))


async def read_queue(client: httpx.AsyncClient, token: str) -> httpx.Response:
    return await client.get("/api/v2/queue", headers=headers(token))


def error(response: httpx.Response) -> tuple[int, str, Any]:
    body = response.json()["error"]
    return response.status_code, body["code"], body["details"]


@pytest.mark.asyncio
async def test_whoami(client, authenticator):
    response = await client.get("/api/v2/whoami", headers=headers("reader"))
    assert response.status_code == 200
    body = response.json()
    expires_at = body.pop("expires_at")
    assert body == {"principal": "reader", "client_id": CLIENT, "role": "QueueServer.Read"}
    assert expires_at.endswith("Z")
    assert datetime.fromisoformat(expires_at).timestamp() == authenticator.expires_at

    agent = (await client.get("/api/v2/whoami", headers=headers("agent-for-alice"))).json()
    assert (agent["principal"], agent["client_id"], agent["role"]) == ("alice", "agent", "QueueServer.Propose")

    nobody = await client.get("/api/v2/whoami", headers=headers("nobody"))
    assert (nobody.status_code, nobody.json()["role"]) == (200, None)

    assert (await suspend(client, "principal", "bob")).status_code == 201
    assert error(await client.get("/api/v2/whoami", headers=headers("bob")))[:2] == (403, "suspended")


@pytest.mark.asyncio
async def test_a_suspended_identity_is_refused_until_lifted(client):
    suspended = await suspend(client, "principal", "bob")
    assert suspended.status_code == 201
    assert (suspended.json()["subject"], suspended.json()["suspended_by"]) == ("bob", "admin")
    assert suspended.json()["suspended_via"] == CLIENT

    assert error(await read_queue(client, "bob")) == (403, "suspended", {"kind": "principal", "subject": "bob"})
    assert (await read_queue(client, "alice")).status_code == 200

    listed = await client.get(SUSPENSIONS, headers=headers("reader"))
    assert [(s["kind"], s["subject"], s["note"]) for s in listed.json()["suspensions"]] == [
        ("principal", "bob", "misbehaving")
    ]

    lifted = await lift(client, "principal", "bob")
    assert (lifted.status_code, lifted.json()) == (200, {"suspensions": []})
    assert (await read_queue(client, "bob")).status_code == 200


@pytest.mark.asyncio
async def test_a_suspended_client_is_refused_whoever_it_acts_for(client):
    assert (await suspend(client, "client", "agent")).status_code == 201
    assert error(await read_queue(client, "agent-for-alice")) == (
        403,
        "suspended",
        {"kind": "client", "subject": "agent"},
    )
    assert (await read_queue(client, "alice")).status_code == 200


@pytest.mark.asyncio
async def test_refused_suspensions(client):
    refused = await suspend(client, "principal", "bob", token="alice")
    assert error(refused)[:2] == (403, "insufficient_role")
    assert refused.json()["error"]["details"]["required_role"] == "QueueServer.Admin"
    assert error(await suspend(client, "principal", "admin"))[:2] == (409, "cannot_suspend_self")
    assert error(await suspend(client, "client", CLIENT))[:2] == (409, "cannot_suspend_self")
    assert error(await suspend(client, "principal", "bob", note=" "))[:2] == (422, "invalid_request")
    assert (await suspend(client, "principal", "bob")).status_code == 201
    assert error(await suspend(client, "principal", "bob"))[:2] == (409, "already_suspended")
    assert error(await lift(client, "client", "nobody-uses-this"))[:2] == (404, "not_found")


@pytest.mark.asyncio
async def test_a_suspended_callers_event_stream_ends(client, authenticator):
    # Suspend bob only once his stream has been authenticated, so it is the open stream that ends.
    opened = asyncio.Event()
    authenticate = authenticator.authenticate

    async def watched(token: str):
        principal = await authenticate(token)
        if principal.id == "bob":
            opened.set()
        return principal

    authenticator.authenticate = watched
    newest = (await client.get("/api/v2/events", headers=headers("reader"))).json()["events"][-1]["event_id"]
    stream_headers = {**headers("bob"), "Last-Event-ID": str(newest)}
    task = asyncio.create_task(client.get("/api/v2/events/stream", headers=stream_headers))
    async with asyncio.timeout(10):
        await opened.wait()
        assert (await suspend(client, "principal", "bob")).status_code == 201
        response = await task
    assert response.status_code == 200
    *_, last = response.text.removesuffix("\n\n").split("\n\n")
    assert last.split("\n")[:2] == [f"id: {newest + 1}", "event: access.suspended"]
