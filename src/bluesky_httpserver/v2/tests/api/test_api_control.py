from __future__ import annotations

import pytest

from .conftest import headers, new_key

CONTROL = "/api/v2/control"


async def events(client):
    return (await client.get("/api/v2/events", headers=headers("reader"))).json()["events"]


@pytest.mark.asyncio
async def test_handover(client):
    current = (await client.get(CONTROL, headers=headers("reader"))).json()["control"]
    again = await client.post(f"{CONTROL}/claim", headers=headers("alice", key=new_key()))
    assert again.status_code == 200
    assert again.json() == current

    held = await client.post(f"{CONTROL}/claim", headers=headers("carol", key=new_key()))
    assert held.status_code == 409
    assert held.json()["error"]["code"] == "control_held"
    assert held.json()["error"]["details"] == {"holder": "alice", "acquired_at": current["acquired_at"]}

    released = await client.post(f"{CONTROL}/release", headers=headers("alice", key=new_key()))
    assert released.status_code == 200
    assert released.json() == {"control": None}

    carol_key = new_key()
    claimed = await client.post(f"{CONTROL}/claim", headers=headers("carol", key=carol_key))
    assert claimed.status_code == 201
    assert claimed.json()["holder"] == "carol"

    replayed = await client.post(f"{CONTROL}/claim", headers=headers("carol", key=carol_key))
    assert replayed.status_code == 201
    assert replayed.json() == claimed.json()
    claims = [(e["event_type"], e["actor_id"]) for e in await events(client)]
    assert claims.count(("control.claimed", "carol")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key, code", [(None, "idempotency_key_required"), ("has space", "invalid_idempotency_key")]
)
async def test_refused_claim(client, key, code):
    response = await client.post(f"{CONTROL}/claim", headers=headers("carol", key=key))
    assert response.status_code == 400
    assert response.json()["error"]["code"] == code


@pytest.mark.asyncio
@pytest.mark.parametrize("route, body", [("claim", None), ("take", {"note": "mine"})])
async def test_control_requires_operate_role(client, route, body):
    response = await client.post(f"{CONTROL}/{route}", json=body, headers=headers("bob", key=new_key()))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "insufficient_role"
    assert response.json()["error"]["details"]["required_role"] == "QueueServer.Operate"


@pytest.mark.asyncio
async def test_take_requires_a_note(client):
    response = await client.post(f"{CONTROL}/take", json={"note": "   "}, headers=headers("admin", key=new_key()))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"


@pytest.mark.asyncio
async def test_take(client):
    response = await client.post(
        f"{CONTROL}/take", json={"note": "beam alignment"}, headers=headers("carol", key=new_key())
    )
    assert response.status_code == 200
    assert response.json()["holder"] == "carol"
    last = (await events(client))[-1]
    assert last["event_type"] == "control.taken"
    assert last["payload"] == {
        "control_uid": response.json()["control_uid"],
        "previous_holder": "alice",
        "note": "beam alignment",
    }
