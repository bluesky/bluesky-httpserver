from __future__ import annotations

from typing import Any

import httpx
import pytest

from ..fake_relay import DEMO_COUNT
from .conftest import headers, new_key, queue

PROPOSALS = "/api/v2/proposals"


def count(num: Any, operation_id: str = "demo.count") -> dict[str, Any]:
    return {"operation_id": operation_id, "operation_version": "1", "parameters": {"num": num}}


async def propose(
    client: httpx.AsyncClient, operations: list[dict[str, Any]] | None = None, *, token: str = "bob"
) -> httpx.Response:
    if operations is None:
        operations = [count(1), count(2)]
    return await client.post(
        PROPOSALS,
        json={"note": "scan the edge", "operations": operations},
        headers=headers(token, key=new_key()),
    )


async def decide(
    client: httpx.AsyncClient,
    proposal_uid: str,
    action: str,
    body: dict[str, Any],
    *,
    token: str = "alice",
    if_match: int | None = None,
) -> httpx.Response:
    return await client.post(
        f"{PROPOSALS}/{proposal_uid}/{action}", json=body, headers=headers(token, if_match=if_match, key=new_key())
    )


async def events(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    return (await client.get("/api/v2/events", headers=headers("reader"))).json()["events"]


def error(response: httpx.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


@pytest.mark.asyncio
async def test_operators_approve_what_others_propose(client):
    before = (await queue(client)).headers["ETag"]
    proposed = await propose(client)
    assert proposed.status_code == 201
    proposal = proposed.json()
    uid = proposal["proposal_uid"]
    assert (proposal["state"], proposal["version"], proposal["proposed_by"]) == ("pending", 1, "bob")
    assert [o["descriptor_sha256"] for o in proposal["operations"]] == [DEMO_COUNT.sha256] * 2
    assert "ETag" not in proposed.headers
    assert (await queue(client)).headers["ETag"] == before

    refused = await decide(client, uid, "approve", {"version": 1}, token="bob", if_match=0)
    assert error(refused) == (403, "insufficient_role")
    assert refused.json()["error"]["details"]["required_role"] == "QueueServer.Operate"
    assert error(await decide(client, uid, "approve", {"version": 1}, token="carol", if_match=0)) == (
        403,
        "control_required",
    )

    approved = await decide(client, uid, "approve", {"version": 1}, if_match=0)
    assert approved.status_code == 200
    assert approved.headers["ETag"] == '"qrev-1"'
    assert (approved.json()["state"], approved.json()["decided_by"]) == ("approved", "alice")
    queued = (await queue(client)).json()["operations"]
    assert [o["operation_uid"] for o in queued] == approved.json()["operation_uids"]
    assert {(o["proposal_uid"], o["submitted_by"]) for o in queued} == {(uid, "alice")}

    listed = await client.get(PROPOSALS, params={"state": "approved"}, headers=headers("reader"))
    assert [p["proposal_uid"] for p in listed.json()["proposals"]] == [uid]
    assert (await client.get(PROPOSALS, headers=headers("reader"))).json() == {"proposals": []}
    assert (await client.get(f"{PROPOSALS}/{uid}", headers=headers("reader"))).json() == approved.json()
    assert error(await client.get(f"{PROPOSALS}/no-such-proposal", headers=headers("reader"))) == (
        404,
        "not_found",
    )


@pytest.mark.asyncio
async def test_a_revised_proposal_is_decided_on_its_new_version(client):
    uid = (await propose(client)).json()["proposal_uid"]
    revision = {"version": 1, "note": "only one", "operations": [count(3)]}
    by_carol = await client.put(f"{PROPOSALS}/{uid}", json=revision, headers=headers("carol", key=new_key()))
    assert error(by_carol) == (403, "not_proposer")

    revised = await client.put(f"{PROPOSALS}/{uid}", json=revision, headers=headers("bob", key=new_key()))
    assert revised.status_code == 200
    assert (revised.json()["version"], revised.json()["note"]) == (2, "only one")

    stale = await decide(client, uid, "approve", {"version": 1}, if_match=0)
    assert error(stale) == (409, "stale_proposal")
    assert stale.json()["error"]["details"] == {"current_version": 2}

    rejected = await decide(client, uid, "reject", {"version": 2, "note": "beam is down"})
    assert rejected.status_code == 200
    assert (rejected.json()["state"], rejected.json()["decision_note"]) == ("rejected", "beam is down")
    last = (await events(client))[-1]
    assert (last["event_type"], last["proposal_uid"]) == ("proposal.rejected", uid)
    assert last["payload"] == {"version": 2, "note": "beam is down"}


@pytest.mark.asyncio
async def test_withdraw(client):
    uid = (await propose(client)).json()["proposal_uid"]
    withdrawn = await decide(client, uid, "withdraw", {"version": 1}, token="bob")
    assert (withdrawn.status_code, withdrawn.json()["state"]) == (200, "withdrawn")
    again = await decide(client, uid, "withdraw", {"version": 1}, token="bob")
    assert error(again) == (409, "proposal_not_pending")
    assert error(await decide(client, uid, "approve", {"version": 1}, if_match=0)) == (409, "proposal_not_pending")


@pytest.mark.asyncio
async def test_operations_are_validated_against_the_catalog(client):
    invalid = await propose(client, [count(1), count(0)])
    assert error(invalid) == (422, "invalid_parameters")
    assert [e["path"] for e in invalid.json()["error"]["details"]["errors"]] == ["$.operations[1].parameters.num"]
    assert error(await propose(client, [count(1, "demo.missing")])) == (422, "unknown_operation")
    assert error(await propose(client, [])) == (422, "invalid_request")
    assert (await client.get(PROPOSALS, headers=headers("reader"))).json() == {"proposals": []}


@pytest.mark.asyncio
async def test_an_agent_for_an_operator_only_proposes(client):
    proposed = await propose(client, token="agent-for-alice")
    assert proposed.status_code == 201
    assert (proposed.json()["proposed_by"], proposed.json()["proposed_via"]) == ("alice", "agent")
    refused = await decide(
        client, proposed.json()["proposal_uid"], "approve", {"version": 1}, token="agent-for-alice"
    )
    assert error(refused) == (403, "insufficient_role")
