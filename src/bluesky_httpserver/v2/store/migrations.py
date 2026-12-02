"""Checksummed schema migrations for the v2 durable store.

Migration 1 may still change until the first v2 release; afterwards schema changes go only into new
migrations, because stored checksums pin every applied migration.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

APPLICATION_ID = 0x42485632
"""SQLite ``application_id`` of a store ("BHV2"); distinguishes it from any other SQLite file."""


@dataclass(frozen=True)
class Migration:
    version: int
    statements: tuple[str, ...]

    @property
    def checksum(self) -> str:
        """SHA-256 hex digest of the stripped statements; pins an applied migration."""
        payload = "\n;\n".join(statement.strip() for statement in self.statements)
        return hashlib.sha256(payload.encode()).hexdigest()


# Queue positions may have gaps (cancel deletes an entry without renumbering); order is ``ORDER BY position``.
_MIGRATION_1 = Migration(
    1,
    (
        """
        CREATE TABLE schema_migrations(
            version INTEGER PRIMARY KEY CHECK(version > 0),
            checksum TEXT NOT NULL,
            applied_at INTEGER NOT NULL CHECK(applied_at >= 0)
        )
        """,
        """
        CREATE TABLE store_metadata(
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            queue_revision INTEGER NOT NULL CHECK(queue_revision >= 0)
        )
        """,
        """
        INSERT INTO store_metadata(singleton, queue_revision) VALUES (1, 0)
        """,
        """
        CREATE TABLE worker(
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            held_closed INTEGER NOT NULL CHECK(held_closed IN (0, 1)),
            destroy_requested_at INTEGER CHECK(destroy_requested_at IS NULL OR destroy_requested_at >= 0)
        )
        """,
        """
        INSERT INTO worker(singleton, held_closed) VALUES (1, 0)
        """,
        """
        CREATE TABLE proposals(
            proposal_uid TEXT PRIMARY KEY,
            version INTEGER NOT NULL CHECK(version >= 1),
            state TEXT NOT NULL CHECK(state IN ('pending', 'withdrawn', 'rejected', 'approved')),
            note TEXT NOT NULL,
            operations_json TEXT NOT NULL,
            proposed_by TEXT NOT NULL,
            proposed_via TEXT NOT NULL,
            created_at INTEGER NOT NULL CHECK(created_at >= 0),
            updated_at INTEGER NOT NULL CHECK(updated_at >= created_at),
            decided_by TEXT,
            decided_via TEXT,
            decision_note TEXT,
            operation_uids_json TEXT,
            CHECK((state IN ('rejected', 'approved')) = (decided_by IS NOT NULL AND decided_via IS NOT NULL)),
            CHECK((state = 'rejected') = (decision_note IS NOT NULL)),
            CHECK((state = 'approved') = (operation_uids_json IS NOT NULL))
        )
        """,
        """
        CREATE INDEX proposals_by_state ON proposals(state, created_at)
        """,
        """
        CREATE TABLE operations(
            operation_uid TEXT PRIMARY KEY,
            seq INTEGER NOT NULL UNIQUE CHECK(seq >= 1),
            operation_id TEXT NOT NULL,
            operation_version TEXT NOT NULL,
            parameters_json TEXT NOT NULL,
            descriptor_sha256 TEXT NOT NULL,
            submitted_by TEXT NOT NULL,
            submitted_via TEXT NOT NULL,
            submitted_at INTEGER NOT NULL CHECK(submitted_at >= 0),
            state TEXT NOT NULL CHECK(state IN (
                'queued', 'cancelled', 'replaced', 'claimed', 'running', 'succeeded', 'failed', 'aborted',
                'unknown'
            )),
            updated_at INTEGER NOT NULL CHECK(updated_at >= submitted_at),
            replaced_by TEXT UNIQUE REFERENCES operations(operation_uid),
            proposal_uid TEXT REFERENCES proposals(proposal_uid),
            CHECK((state = 'replaced') = (replaced_by IS NOT NULL))
        )
        """,
        """
        CREATE TABLE queue_entries(
            operation_uid TEXT PRIMARY KEY REFERENCES operations(operation_uid),
            position INTEGER NOT NULL UNIQUE CHECK(position >= 0)
        )
        """,
        """
        CREATE TABLE control(
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            control_uid TEXT NOT NULL UNIQUE,
            holder TEXT NOT NULL,
            acquired_at INTEGER NOT NULL CHECK(acquired_at >= 0)
        )
        """,
        """
        CREATE TABLE suspensions(
            kind TEXT NOT NULL CHECK(kind IN ('principal', 'client')),
            subject TEXT NOT NULL,
            note TEXT NOT NULL,
            suspended_by TEXT NOT NULL,
            suspended_via TEXT NOT NULL,
            suspended_at INTEGER NOT NULL CHECK(suspended_at >= 0),
            PRIMARY KEY(kind, subject)
        )
        """,
        """
        CREATE TABLE queue_executions(
            queue_execution_uid TEXT PRIMARY KEY,
            state TEXT NOT NULL CHECK(state IN ('running', 'stopping', 'blocked', 'completed', 'stopped')),
            policy TEXT NOT NULL CHECK(policy IN ('stop_on_failure', 'continue_on_failure')),
            started_by TEXT NOT NULL,
            started_via TEXT NOT NULL,
            started_at INTEGER NOT NULL CHECK(started_at >= 0),
            updated_at INTEGER NOT NULL CHECK(updated_at >= 0),
            keep_open INTEGER NOT NULL CHECK(keep_open IN (0, 1))
        )
        """,
        """
        CREATE UNIQUE INDEX queue_executions_one_active
        ON queue_executions(state IN ('running', 'stopping', 'blocked'))
        WHERE state IN ('running', 'stopping', 'blocked')
        """,
        """
        CREATE TABLE attempts(
            attempt_uid TEXT PRIMARY KEY,
            operation_uid TEXT NOT NULL REFERENCES operations(operation_uid),
            queue_execution_uid TEXT NOT NULL REFERENCES queue_executions(queue_execution_uid),
            state TEXT NOT NULL CHECK(state IN (
                'claimed', 'running', 'succeeded', 'failed', 'aborted', 'unknown'
            )),
            claimed_at INTEGER NOT NULL CHECK(claimed_at >= 0),
            updated_at INTEGER NOT NULL CHECK(updated_at >= 0),
            item_uid TEXT,
            diagnostic TEXT,
            traceback TEXT,
            pause_requested TEXT CHECK(pause_requested IS NULL OR pause_requested IN ('deferred', 'immediate')),
            pause_requested_at INTEGER,
            resume_requested_at INTEGER,
            end_requested TEXT CHECK(end_requested IS NULL OR end_requested IN ('stop', 'abort', 'halt')),
            end_requested_at INTEGER,
            paused_at INTEGER,
            CHECK(state != 'running' OR item_uid IS NOT NULL),
            CHECK((pause_requested IS NULL) = (pause_requested_at IS NULL)),
            CHECK((end_requested IS NULL) = (end_requested_at IS NULL))
        )
        """,
        """
        CREATE UNIQUE INDEX attempts_one_live
        ON attempts(state IN ('claimed', 'running')) WHERE state IN ('claimed', 'running')
        """,
        """
        CREATE UNIQUE INDEX attempts_one_per_operation ON attempts(operation_uid)
        """,
        """
        CREATE TABLE events(
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp INTEGER NOT NULL CHECK(timestamp >= 0),
            actor_kind TEXT NOT NULL CHECK(actor_kind IN ('principal', 'scheduler', 'system')),
            actor_id TEXT NOT NULL,
            client_id TEXT CHECK((actor_kind = 'principal') = (client_id IS NOT NULL)),
            event_type TEXT NOT NULL,
            operation_uid TEXT REFERENCES operations(operation_uid),
            queue_execution_uid TEXT REFERENCES queue_executions(queue_execution_uid),
            attempt_uid TEXT REFERENCES attempts(attempt_uid),
            proposal_uid TEXT REFERENCES proposals(proposal_uid),
            queue_revision INTEGER NOT NULL CHECK(queue_revision >= 0),
            payload_json TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE idempotency_records(
            principal TEXT NOT NULL,
            method TEXT NOT NULL,
            path TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            request_hash TEXT NOT NULL,
            status_code INTEGER NOT NULL,
            body_json TEXT NOT NULL,
            etag TEXT,
            created_at INTEGER NOT NULL CHECK(created_at >= 0),
            PRIMARY KEY(principal, method, path, idempotency_key)
        )
        """,
        """
        CREATE TRIGGER operations_identity_immutable
        BEFORE UPDATE OF operation_uid, seq, operation_id, operation_version, parameters_json,
                         descriptor_sha256, submitted_by, submitted_via, submitted_at, proposal_uid
        ON operations
        BEGIN
            SELECT RAISE(ABORT, 'operation identity is immutable');
        END
        """,
        """
        CREATE TRIGGER operations_history_preserved
        BEFORE DELETE ON operations
        BEGIN
            SELECT RAISE(ABORT, 'operations cannot be deleted');
        END
        """,
        """
        CREATE TRIGGER proposals_identity_immutable
        BEFORE UPDATE OF proposal_uid, proposed_by, created_at
        ON proposals
        BEGIN
            SELECT RAISE(ABORT, 'proposal identity is immutable');
        END
        """,
        """
        CREATE TRIGGER proposals_history_preserved
        BEFORE DELETE ON proposals
        BEGIN
            SELECT RAISE(ABORT, 'proposals cannot be deleted');
        END
        """,
        """
        CREATE TRIGGER events_append_only_update
        BEFORE UPDATE ON events
        BEGIN
            SELECT RAISE(ABORT, 'events are append-only');
        END
        """,
        """
        CREATE TRIGGER events_append_only_delete
        BEFORE DELETE ON events
        BEGIN
            SELECT RAISE(ABORT, 'events are append-only');
        END
        """,
        """
        CREATE TRIGGER attempts_history_preserved
        BEFORE DELETE ON attempts
        BEGIN
            SELECT RAISE(ABORT, 'attempts cannot be deleted');
        END
        """,
        """
        CREATE TRIGGER queue_executions_history_preserved
        BEFORE DELETE ON queue_executions
        BEGIN
            SELECT RAISE(ABORT, 'queue executions cannot be deleted');
        END
        """,
    ),
)

MIGRATIONS: tuple[Migration, ...] = (_MIGRATION_1,)
