from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from bluesky_httpserver.v2.catalog import Catalog
from bluesky_httpserver.v2.gateway import WorkerGateway
from bluesky_httpserver.v2.settings import Settings
from bluesky_httpserver.v2.store import (
    AttemptRecord,
    AttemptState,
    ControlRecord,
    FailurePolicy,
    OperationRecord,
    OperationSpec,
    ProposalRecord,
    QueueExecutionRecord,
    QueueSnapshot,
    Store,
)

from .fake_relay import DEMO_COUNT, FakeRelay


class FakeClock:
    """Store clock that moves only when told to."""

    def __init__(self, now: int = 1_700_000_000_000_000):
        self.now = now

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += int(seconds * 1_000_000)


class FakeMonotonic:
    """Monotonic clock that moves only when told to."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "controller.sqlite"


@pytest_asyncio.fixture
async def store(db_path: Path, clock: FakeClock) -> AsyncIterator[Store]:
    s = await Store.open(db_path, clock=clock)
    try:
        await claim_control(s)
        yield s
    finally:
        await s.close()


@pytest.fixture
def relay() -> FakeRelay:
    return FakeRelay(Catalog([DEMO_COUNT]))


@pytest.fixture
def monotonic() -> FakeMonotonic:
    return FakeMonotonic()


@pytest.fixture
def gateway(store: Store, relay: FakeRelay, monotonic: FakeMonotonic) -> WorkerGateway:
    return WorkerGateway(store=store, relay=relay, user_group="primary", monotonic=monotonic)


def server_settings(store_path: Path, **gateway: float) -> Settings:
    """Settings of a controller with a store at ``store_path``, the given `GatewaySettings`, an ephemeral
    port, and a manager address the fake relays never use."""
    return Settings.model_validate(
        {
            "store_path": str(store_path),
            "user_group": "primary",
            "identity": {
                "provider": "oidc",
                "issuer": "https://idp.example/realms/facility",
                "audience": "queueserver-api",
                "jwks_uri": "https://idp.example/realms/facility/keys",
                "clients": {CLIENT: "admin"},
            },
            "manager": {
                "control_address": f"ipc://{store_path.parent}/manager-control",
                "info_address": f"ipc://{store_path.parent}/manager-info",
            },
            "server": {"port": 0},
            "gateway": gateway,
        }
    )


# The client application the tests' principals act through, unless a test names another.
CLIENT = "cli"


async def claim_control(store: Store, principal: str = "alice", *, client_id: str = CLIENT) -> ControlRecord:
    return (await store.write(lambda tx: tx.claim_control(principal=principal, client_id=client_id)))[0]


async def submit(
    store: Store,
    revision: int,
    operation_id: str = "demo.count",
    parameters: dict[str, Any] | None = None,
    *,
    position: int | None = None,
    principal: str = "alice",
    client_id: str = CLIENT,
) -> tuple[OperationRecord, int]:
    return await store.write(
        lambda tx: tx.submit(
            principal=principal,
            client_id=client_id,
            expected_revision=revision,
            operation_id=operation_id,
            operation_version="1",
            parameters=parameters or {"num": 1},
            descriptor_sha256="0" * 64,
            position=position,
        )
    )


async def propose(
    store: Store,
    operations: Sequence[OperationSpec] | None = None,
    note: str = "why",
    *,
    principal: str = "bob",
    client_id: str = CLIENT,
) -> ProposalRecord:
    """Propose ``operations``, by default two ``demo.count``s with ``num`` 1 and 2."""
    if operations is None:
        operations = [OperationSpec("demo.count", "1", {"num": n}, "0" * 64) for n in (1, 2)]
    return await store.write(
        lambda tx: tx.propose(principal=principal, client_id=client_id, note=note, operations=operations)
    )


async def approve(
    store: Store, revision: int, proposal_uid: str, version: int = 1, *, principal: str = "alice"
) -> tuple[ProposalRecord, int]:
    return await store.write(
        lambda tx: tx.approve_proposal(
            principal=principal,
            client_id=CLIENT,
            expected_revision=revision,
            proposal_uid=proposal_uid,
            version=version,
            validate=lambda operations: ["0" * 64] * len(operations),
        )
    )


async def cancel(
    store: Store, revision: int, operation_uid: str, *, principal: str = "alice", client_id: str = CLIENT
) -> tuple[OperationRecord, int]:
    return await store.write(
        lambda tx: tx.cancel(
            principal=principal, client_id=client_id, expected_revision=revision, operation_uid=operation_uid
        )
    )


async def replace(
    store: Store, revision: int, operation_uid: str, *, principal: str = "alice", client_id: str = CLIENT
) -> tuple[OperationRecord, int]:
    return await store.write(
        lambda tx: tx.replace(
            principal=principal,
            client_id=client_id,
            expected_revision=revision,
            operation_uid=operation_uid,
            operation_id="demo.count",
            operation_version="1",
            parameters={"num": 2},
            descriptor_sha256="1" * 64,
        )
    )


async def reorder(
    store: Store,
    revision: int,
    operation_uids: Sequence[str],
    *,
    principal: str = "alice",
    client_id: str = CLIENT,
) -> QueueSnapshot:
    return await store.write(
        lambda tx: tx.reorder(
            principal=principal, client_id=client_id, expected_revision=revision, operation_uids=operation_uids
        )
    )


async def revision_and_event_count(store: Store) -> tuple[int, int]:
    return (await store.read(lambda tx: tx.queue())).revision, len(await store.events_after(0))


async def start(
    store: Store,
    revision: int,
    policy: FailurePolicy = FailurePolicy.STOP_ON_FAILURE,
    *,
    keep_open: bool = False,
    principal: str = "alice",
    client_id: str = CLIENT,
) -> tuple[QueueExecutionRecord, int]:
    return await store.write(
        lambda tx: tx.start_queue_execution(
            principal=principal,
            client_id=client_id,
            expected_revision=revision,
            policy=policy,
            keep_open=keep_open,
        )
    )


async def stop(
    store: Store, revision: int, queue_execution_uid: str, *, principal: str = "alice", client_id: str = CLIENT
) -> tuple[QueueExecutionRecord, int]:
    return await store.write(
        lambda tx: tx.stop_queue_execution(
            principal=principal,
            client_id=client_id,
            expected_revision=revision,
            queue_execution_uid=queue_execution_uid,
        )
    )


async def claim(store: Store) -> tuple[AttemptRecord, OperationRecord, int] | None:
    return await store.write(lambda tx: tx.claim_next())


async def claimed(store: Store) -> tuple[AttemptRecord, OperationRecord, int]:
    result = await claim(store)
    assert result is not None
    return result


async def mark_running(store: Store, attempt_uid: str, item_uid: str = "item-1") -> tuple[AttemptRecord, int]:
    return await store.write(lambda tx: tx.mark_attempt_running(attempt_uid=attempt_uid, item_uid=item_uid))


async def finish(
    store: Store,
    attempt_uid: str,
    state: AttemptState = AttemptState.SUCCEEDED,
    diagnostic: str | None = None,
) -> tuple[AttemptRecord, int]:
    return await store.write(
        lambda tx: tx.finish_attempt(attempt_uid=attempt_uid, state=state, diagnostic=diagnostic)
    )
