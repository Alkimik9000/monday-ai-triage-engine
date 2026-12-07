"""Async SQLite WAL repository for idempotency locks, CRM cache, HITL outbox, and telemetry."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from triage_engine.domain.triage import TelemetryMetrics

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS processed_events (
    event_id TEXT PRIMARY KEY,
    lead_key TEXT NOT NULL,
    channel TEXT NOT NULL,
    status TEXT NOT NULL,
    monday_item_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lead_item_map (
    lead_key TEXT PRIMARY KEY,
    monday_item_id TEXT NOT NULL,
    display_name TEXT NOT NULL,
    last_urgency TEXT NOT NULL,
    last_fit_score INTEGER NOT NULL,
    touch_count INTEGER NOT NULL DEFAULT 1,
    draft_followup TEXT NOT NULL DEFAULT '',
    phone_e164 TEXT,
    email TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lead_item_monday_id ON lead_item_map(monday_item_id);

CREATE TABLE IF NOT EXISTS suppression_list (
    lead_key TEXT PRIMARY KEY,
    monday_item_id TEXT,
    reason TEXT NOT NULL,
    suppressed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_suppression_item_id ON suppression_list(monday_item_id);

CREATE TABLE IF NOT EXISTS webhook_triggers (
    trigger_uuid TEXT PRIMARY KEY,
    item_id TEXT NOT NULL,
    status_label TEXT NOT NULL,
    processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hitl_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    lead_key TEXT,
    channel TEXT NOT NULL,
    recipient TEXT NOT NULL,
    message_body TEXT NOT NULL,
    delivery_status TEXT NOT NULL DEFAULT 'queued_local',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model_id TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    latency_ms REAL NOT NULL,
    estimated_cost_usd REAL NOT NULL,
    used_fallback INTEGER NOT NULL,
    zero_llm_fast_path INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dead_letter_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    error_type TEXT NOT NULL,
    error_detail TEXT NOT NULL,
    raw_payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


@dataclass(slots=True)
class CachedLeadRecord:
    """Local SQLite mapping between canonical lead_key and monday.com item ID."""

    lead_key: str
    monday_item_id: str
    display_name: str
    last_urgency: str
    last_fit_score: int
    touch_count: int
    draft_followup: str
    phone_e164: str | None
    email: str | None


@dataclass(slots=True)
class OutboxEntry:
    """Dispatched human-approved follow-up stored in local outbox."""

    id: int
    item_id: str
    lead_key: str | None
    channel: str
    recipient: str
    message_body: str
    created_at: str
    delivery_status: str = "queued_local"


class KeyedLockRegistry:
    """In-process per-key asyncio.Lock registry preventing local race conditions."""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}

    def get(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock


class SQLiteRepository:
    """Async SQLite WAL persistence layer for idempotency and telemetry."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_str = str(db_path)
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        self.lead_locks = KeyedLockRegistry()

    async def initialize(self) -> None:
        """Open connection, enable WAL pragmas, and ensure schema exists."""
        if self._conn is not None:
            return
        if self._db_str != ":memory:":
            Path(self._db_str).parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self._db_str)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA synchronous=NORMAL;")
        await conn.execute("PRAGMA busy_timeout=5000;")
        await conn.execute("PRAGMA foreign_keys=ON;")
        await conn.executescript(_SCHEMA_SQL)
        # Lightweight additive migration for pre-existing local SQLite databases
        cursor = await conn.execute("PRAGMA table_info(hitl_outbox)")
        outbox_cols = {str(row["name"]) for row in await cursor.fetchall()}
        if "delivery_status" not in outbox_cols:
            await conn.execute(
                "ALTER TABLE hitl_outbox ADD COLUMN delivery_status TEXT NOT NULL DEFAULT 'queued_local'"
            )
        await conn.commit()
        self._conn = conn

    async def close(self) -> None:
        """Close the SQLite connection cleanly."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("SQLiteRepository.initialize() must be awaited before use")
        return self._conn

    async def try_claim_event(self, event_id: str, lead_key: str, channel: str) -> bool:
        """Atomically claim an event_id; returns True only for the first caller."""
        conn = self._require_conn()
        now_iso = datetime.now(UTC).isoformat()
        async with self._write_lock:
            cursor = await conn.execute(
                """
                INSERT OR IGNORE INTO processed_events
                    (event_id, lead_key, channel, status, monday_item_id, created_at)
                VALUES (?, ?, ?, 'IN_PROGRESS', NULL, ?)
                """,
                (event_id, lead_key, channel, now_iso),
            )
            await conn.commit()
            return cursor.rowcount == 1

    async def release_event_claim(self, event_id: str) -> None:
        """Release an IN_PROGRESS claim after a retryable failure so webhook retries succeed."""
        conn = self._require_conn()
        async with self._write_lock:
            await conn.execute(
                """
                DELETE FROM processed_events
                WHERE event_id = ? AND status = 'IN_PROGRESS'
                """,
                (event_id,),
            )
            await conn.commit()

    async def mark_event_completed(
        self,
        event_id: str,
        status: str,
        monday_item_id: str | None = None,
    ) -> None:
        """Finalize processed_events row status and linked monday_item_id."""
        conn = self._require_conn()
        async with self._write_lock:
            await conn.execute(
                """
                UPDATE processed_events
                SET status = ?, monday_item_id = COALESCE(?, monday_item_id)
                WHERE event_id = ?
                """,
                (status, monday_item_id, event_id),
            )
            await conn.commit()

    async def get_lead_by_key(self, lead_key: str) -> CachedLeadRecord | None:
        """Fetch cached monday_item_id and metadata by canonical lead_key."""
        conn = self._require_conn()
        cursor = await conn.execute(
            "SELECT * FROM lead_item_map WHERE lead_key = ?",
            (lead_key,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return CachedLeadRecord(
            lead_key=str(row["lead_key"]),
            monday_item_id=str(row["monday_item_id"]),
            display_name=str(row["display_name"]),
            last_urgency=str(row["last_urgency"]),
            last_fit_score=int(row["last_fit_score"]),
            touch_count=int(row["touch_count"]),
            draft_followup=str(row["draft_followup"]),
            phone_e164=row["phone_e164"],
            email=row["email"],
        )

    async def get_lead_by_item_id(self, monday_item_id: str) -> CachedLeadRecord | None:
        """Fetch cached lead context by monday.com item/pulse ID (used by HITL webhooks)."""
        conn = self._require_conn()
        cursor = await conn.execute(
            "SELECT * FROM lead_item_map WHERE monday_item_id = ?",
            (str(monday_item_id),),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return CachedLeadRecord(
            lead_key=str(row["lead_key"]),
            monday_item_id=str(row["monday_item_id"]),
            display_name=str(row["display_name"]),
            last_urgency=str(row["last_urgency"]),
            last_fit_score=int(row["last_fit_score"]),
            touch_count=int(row["touch_count"]),
            draft_followup=str(row["draft_followup"]),
            phone_e164=row["phone_e164"],
            email=row["email"],
        )

    async def upsert_lead_mapping(
        self,
        *,
        lead_key: str,
        monday_item_id: str,
        display_name: str,
        urgency: str,
        fit_score: int,
        draft_followup: str,
        phone_e164: str | None,
        email: str | None,
    ) -> int:
        """Insert or update lead_item_map and return updated touch_count."""
        conn = self._require_conn()
        now_iso = datetime.now(UTC).isoformat()
        async with self._write_lock:
            await conn.execute(
                """
                INSERT INTO lead_item_map (
                    lead_key, monday_item_id, display_name, last_urgency,
                    last_fit_score, touch_count, draft_followup, phone_e164, email, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(lead_key) DO UPDATE SET
                    monday_item_id = excluded.monday_item_id,
                    display_name = excluded.display_name,
                    last_urgency = excluded.last_urgency,
                    last_fit_score = MAX(lead_item_map.last_fit_score, excluded.last_fit_score),
                    touch_count = lead_item_map.touch_count + 1,
                    draft_followup = excluded.draft_followup,
                    phone_e164 = COALESCE(excluded.phone_e164, lead_item_map.phone_e164),
                    email = COALESCE(excluded.email, lead_item_map.email),
                    updated_at = excluded.updated_at
                """,
                (
                    lead_key,
                    monday_item_id,
                    display_name,
                    urgency,
                    fit_score,
                    draft_followup,
                    phone_e164,
                    email,
                    now_iso,
                ),
            )
            await conn.commit()
        updated = await self.get_lead_by_key(lead_key)
        return updated.touch_count if updated else 1

    async def is_suppressed(self, lead_key: str) -> bool:
        """Check whether lead_key was disqualified/suppressed by a rep."""
        conn = self._require_conn()
        cursor = await conn.execute(
            "SELECT 1 FROM suppression_list WHERE lead_key = ?",
            (lead_key,),
        )
        return (await cursor.fetchone()) is not None

    async def suppress_lead(
        self,
        lead_key: str,
        monday_item_id: str | None,
        reason: str,
    ) -> None:
        """Add lead_key to suppression/DNC table on HITL Disqualified transition."""
        conn = self._require_conn()
        now_iso = datetime.now(UTC).isoformat()
        async with self._write_lock:
            await conn.execute(
                """
                INSERT INTO suppression_list (lead_key, monday_item_id, reason, suppressed_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(lead_key) DO UPDATE SET
                    monday_item_id = COALESCE(excluded.monday_item_id, suppression_list.monday_item_id),
                    reason = excluded.reason,
                    suppressed_at = excluded.suppressed_at
                """,
                (lead_key, monday_item_id, reason, now_iso),
            )
            await conn.commit()

    async def try_claim_webhook_trigger(
        self,
        trigger_uuid: str,
        item_id: str,
        status_label: str,
    ) -> bool:
        """Deduplicate monday.com webhook deliveries by event.triggerUuid."""
        conn = self._require_conn()
        now_iso = datetime.now(UTC).isoformat()
        async with self._write_lock:
            cursor = await conn.execute(
                """
                INSERT OR IGNORE INTO webhook_triggers
                    (trigger_uuid, item_id, status_label, processed_at)
                VALUES (?, ?, ?, ?)
                """,
                (trigger_uuid, item_id, status_label, now_iso),
            )
            await conn.commit()
            return cursor.rowcount == 1

    async def enqueue_hitl_outbox(
        self,
        *,
        item_id: str,
        lead_key: str | None,
        channel: str,
        recipient: str,
        message_body: str,
        delivery_status: str = "queued_local",
    ) -> OutboxEntry:
        """Record a human-approved follow-up message in hitl_outbox."""
        conn = self._require_conn()
        now_iso = datetime.now(UTC).isoformat()
        async with self._write_lock:
            cursor = await conn.execute(
                """
                INSERT INTO hitl_outbox (
                    item_id, lead_key, channel, recipient, message_body, delivery_status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (item_id, lead_key, channel, recipient, message_body, delivery_status, now_iso),
            )
            await conn.commit()
            row_id = int(cursor.lastrowid or 0)
        return OutboxEntry(
            id=row_id,
            item_id=item_id,
            lead_key=lead_key,
            channel=channel,
            recipient=recipient,
            message_body=message_body,
            created_at=now_iso,
            delivery_status=delivery_status,
        )

    async def update_outbox_delivery_status(self, outbox_id: int, delivery_status: str) -> None:
        """Update delivery status ('queued_local', 'delivered', 'delivery_failed') for an outbox item."""
        conn = self._require_conn()
        async with self._write_lock:
            await conn.execute(
                "UPDATE hitl_outbox SET delivery_status = ? WHERE id = ?",
                (delivery_status, outbox_id),
            )
            await conn.commit()

    async def list_outbox(self, item_id: str | None = None) -> list[OutboxEntry]:
        """Return dispatched outbox entries (optionally filtered by monday item_id)."""
        conn = self._require_conn()
        if item_id is not None:
            cursor = await conn.execute(
                "SELECT * FROM hitl_outbox WHERE item_id = ? ORDER BY id ASC",
                (item_id,),
            )
        else:
            cursor = await conn.execute("SELECT * FROM hitl_outbox ORDER BY id ASC")
        rows = await cursor.fetchall()
        return [
            OutboxEntry(
                id=int(r["id"]),
                item_id=str(r["item_id"]),
                lead_key=r["lead_key"],
                channel=str(r["channel"]),
                recipient=str(r["recipient"]),
                message_body=str(r["message_body"]),
                created_at=str(r["created_at"]),
                delivery_status=str(r["delivery_status"]),
            )
            for r in rows
        ]

    async def record_telemetry(self, event_id: str, metrics: TelemetryMetrics) -> None:
        """Persist LLM token, latency, and estimated USD cost telemetry."""
        conn = self._require_conn()
        now_iso = datetime.now(UTC).isoformat()
        async with self._write_lock:
            await conn.execute(
                """
                INSERT INTO llm_telemetry (
                    event_id, provider, model_id, prompt_tokens, completion_tokens,
                    latency_ms, estimated_cost_usd, used_fallback, zero_llm_fast_path, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    metrics.provider,
                    metrics.model_id,
                    metrics.prompt_tokens,
                    metrics.completion_tokens,
                    metrics.latency_ms,
                    metrics.estimated_cost_usd,
                    int(metrics.used_fallback),
                    int(metrics.zero_llm_fast_path),
                    now_iso,
                ),
            )
            await conn.commit()

    async def record_dead_letter(
        self,
        event_id: str,
        error_type: str,
        error_detail: str,
        raw_payload: str,
    ) -> None:
        """Persist non-retryable failures (e.g., MondaySchemaError) to dead_letter_queue."""
        conn = self._require_conn()
        now_iso = datetime.now(UTC).isoformat()
        async with self._write_lock:
            await conn.execute(
                """
                INSERT INTO dead_letter_queue
                    (event_id, error_type, error_detail, raw_payload, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (event_id, error_type, error_detail[:1000], raw_payload, now_iso),
            )
            await conn.commit()

    async def list_dead_letters(self) -> list[dict[str, str]]:
        """Inspect dead-letter rows in tests and operational diagnostics."""
        conn = self._require_conn()
        cursor = await conn.execute("SELECT * FROM dead_letter_queue ORDER BY id ASC")
        rows = await cursor.fetchall()
        return [
            {
                "event_id": str(r["event_id"]),
                "error_type": str(r["error_type"]),
                "error_detail": str(r["error_detail"]),
                "raw_payload": str(r["raw_payload"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    async def get_telemetry_summary(self) -> dict[str, float | int]:
        """Aggregate telemetry stats for /metrics endpoint and CLI diagnostics."""
        conn = self._require_conn()
        cursor = await conn.execute(
            """
            SELECT
                COUNT(*) AS total_events,
                COALESCE(SUM(prompt_tokens), 0) AS total_prompt_tokens,
                COALESCE(SUM(completion_tokens), 0) AS total_completion_tokens,
                COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms,
                COALESCE(SUM(estimated_cost_usd), 0.0) AS total_cost_usd,
                COALESCE(SUM(zero_llm_fast_path), 0) AS fast_path_count,
                COALESCE(SUM(used_fallback), 0) AS fallback_count
            FROM llm_telemetry
            """
        )
        row = await cursor.fetchone()
        if row is None:
            return {
                "total_events": 0,
                "total_prompt_tokens": 0,
                "total_completion_tokens": 0,
                "avg_latency_ms": 0.0,
                "total_cost_usd": 0.0,
                "fast_path_count": 0,
                "fallback_count": 0,
            }
        return {
            "total_events": int(row["total_events"]),
            "total_prompt_tokens": int(row["total_prompt_tokens"]),
            "total_completion_tokens": int(row["total_completion_tokens"]),
            "avg_latency_ms": round(float(row["avg_latency_ms"]), 2),
            "total_cost_usd": round(float(row["total_cost_usd"]), 6),
            "fast_path_count": int(row["fast_path_count"]),
            "fallback_count": int(row["fallback_count"]),
        }
