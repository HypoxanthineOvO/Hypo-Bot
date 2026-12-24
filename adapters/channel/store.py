"""Persistent SQLite store for the generic Hypo-Channel v1 adapter.

Reuses ``adapters.kit.AdapterStore`` for outbound idempotency records, pending inbound
events, and rejected event isolation; adds cursors, audit logs, persistent pending
attachment retries, and Hypo-Channel v1 write receipts (including ``needs_review``).
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from adapters.kit import AdapterStore
from hypo_agent.schema import now
from hypo_agent.schema.channel_v1 import WriteReceipt


class ChannelStore(AdapterStore):
    def __init__(self, directory):
        super().__init__(directory)
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS channel_cursor(
              scope TEXT PRIMARY KEY,
              cursor TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS channel_audit(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              channel TEXT NOT NULL,
              kind TEXT NOT NULL,
              detail TEXT NOT NULL,
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS channel_pending_attachments(
              channel TEXT NOT NULL,
              message_id TEXT NOT NULL,
              asset_id TEXT NOT NULL,
              place_json TEXT NOT NULL,
              sender_json TEXT NOT NULL,
              occurred_at TEXT NOT NULL,
              attempts INTEGER NOT NULL DEFAULT 0,
              next_retry_at REAL NOT NULL,
              PRIMARY KEY(channel, message_id, asset_id)
            );
            CREATE TABLE IF NOT EXISTS channel_write_receipts(
              channel TEXT NOT NULL,
              snd_id TEXT NOT NULL,
              idempotency_key TEXT NOT NULL,
              task_id TEXT,
              status TEXT NOT NULL,
              message_id TEXT,
              receipt_json TEXT NOT NULL,
              attempt INTEGER NOT NULL DEFAULT 1,
              updated_at TEXT NOT NULL,
              PRIMARY KEY(channel, snd_id)
            );
            CREATE TABLE IF NOT EXISTS channel_conversations(
              channel TEXT NOT NULL,
              conversation_id TEXT NOT NULL,
              kind TEXT NOT NULL,
              thread_id TEXT,
              updated_at TEXT NOT NULL,
              PRIMARY KEY(channel, conversation_id)
            );
            """
        )
        try:
            self.db.execute("ALTER TABLE channel_write_receipts ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1")
        except sqlite3.OperationalError:
            pass

    def get_cursor(self, scope: str) -> str | None:
        row = self.db.execute("SELECT cursor FROM channel_cursor WHERE scope=?", (scope,)).fetchone()
        return row[0] if row else None

    def set_cursor(self, scope: str, cursor: str) -> None:
        self.db.execute(
            "INSERT INTO channel_cursor(scope, cursor, updated_at) VALUES(?,?,?) "
            "ON CONFLICT(scope) DO UPDATE SET cursor=excluded.cursor, updated_at=excluded.updated_at",
            (scope, str(cursor), now().isoformat()),
        )

    def clear_cursors(self) -> None:
        self.db.execute("DELETE FROM channel_cursor")

    def record_audit(self, channel: str, kind: str, detail: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT INTO channel_audit(channel, kind, detail, created_at) VALUES(?,?,?,?)",
            (channel, kind, json.dumps(detail, ensure_ascii=False), now().isoformat()),
        )

    def list_audit(self, channel: str | None = None, *, kind: str | None = None) -> list[dict[str, Any]]:
        clauses, params = [], []
        if channel is not None:
            clauses.append("channel=?")
            params.append(channel)
        if kind is not None:
            clauses.append("kind=?")
            params.append(kind)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db.execute(
            f"SELECT channel, kind, detail, created_at FROM channel_audit{where} ORDER BY id",
            params,
        ).fetchall()
        return [
            {"channel": row[0], "kind": row[1], "detail": json.loads(row[2]), "created_at": row[3]}
            for row in rows
        ]

    def queue_pending_attachment(
        self,
        channel: str,
        message_id: str,
        asset_id: str,
        place_json: str,
        sender_json: str,
        occurred_at: str,
        next_retry_at: float,
    ) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO channel_pending_attachments"
            "(channel, message_id, asset_id, place_json, sender_json, occurred_at, attempts, next_retry_at) "
            "VALUES(?,?,?,?,?,?,0,?)",
            (channel, message_id, asset_id, place_json, sender_json, occurred_at, next_retry_at),
        )

    def due_pending_attachments(self, channel: str, now_ts: float, limit: int) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT message_id, asset_id, place_json, sender_json, occurred_at, attempts "
            "FROM channel_pending_attachments WHERE channel=? AND next_retry_at<=? "
            "ORDER BY next_retry_at LIMIT ?",
            (channel, now_ts, limit),
        ).fetchall()
        return [
            {
                "message_id": row[0],
                "asset_id": row[1],
                "place_json": row[2],
                "sender_json": row[3],
                "occurred_at": row[4],
                "attempts": row[5],
            }
            for row in rows
        ]

    def bump_pending_attachment(self, channel: str, message_id: str, asset_id: str, attempts: int, next_retry_at: float) -> None:
        self.db.execute(
            "UPDATE channel_pending_attachments SET attempts=?, next_retry_at=? "
            "WHERE channel=? AND message_id=? AND asset_id=?",
            (attempts, next_retry_at, channel, message_id, asset_id),
        )

    def remove_pending_attachment(self, channel: str, message_id: str, asset_id: str) -> None:
        self.db.execute(
            "DELETE FROM channel_pending_attachments WHERE channel=? AND message_id=? AND asset_id=?",
            (channel, message_id, asset_id),
        )

    def get_write_receipt_entry(self, channel: str, snd_id: str) -> tuple[WriteReceipt, int] | None:
        row = self.db.execute(
            "SELECT receipt_json, attempt FROM channel_write_receipts WHERE channel=? AND snd_id=?",
            (channel, snd_id),
        ).fetchone()
        return (WriteReceipt.model_validate_json(row[0]), int(row[1])) if row else None

    def get_write_receipt(self, channel: str, snd_id: str) -> WriteReceipt | None:
        entry = self.get_write_receipt_entry(channel, snd_id)
        return entry[0] if entry else None

    def put_write_receipt(self, channel: str, snd_id: str, receipt: WriteReceipt, *, attempt: int | None = None) -> None:
        if attempt is None:
            existing = self.db.execute(
                "SELECT attempt FROM channel_write_receipts WHERE channel=? AND snd_id=?",
                (channel, snd_id),
            ).fetchone()
            attempt = int(existing[0]) if existing else 1
        self.db.execute(
            "INSERT INTO channel_write_receipts"
            "(channel, snd_id, idempotency_key, task_id, status, message_id, receipt_json, attempt, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(channel, snd_id) DO UPDATE SET "
            "idempotency_key=excluded.idempotency_key, "
            "task_id=excluded.task_id, status=excluded.status, message_id=excluded.message_id, "
            "receipt_json=excluded.receipt_json, attempt=excluded.attempt, updated_at=excluded.updated_at",
            (
                channel,
                snd_id,
                receipt.idempotency_key,
                receipt.task_id,
                receipt.status,
                receipt.message_id,
                receipt.model_dump_json(),
                attempt,
                now().isoformat(),
            ),
        )

    def put_conversation(self, channel: str, conversation_id: str, kind: str, thread_id: str | None = None) -> None:
        if not conversation_id or kind not in ("direct", "group", "channel"):
            return
        self.db.execute(
            "INSERT INTO channel_conversations(channel, conversation_id, kind, thread_id, updated_at) "
            "VALUES(?,?,?,?,?) "
            "ON CONFLICT(channel, conversation_id) DO UPDATE SET "
            "kind=excluded.kind, thread_id=COALESCE(excluded.thread_id, channel_conversations.thread_id), "
            "updated_at=excluded.updated_at",
            (channel, conversation_id, kind, thread_id, now().isoformat()),
        )

    def get_conversation(self, channel: str, conversation_id: str) -> tuple[str, str | None] | None:
        row = self.db.execute(
            "SELECT kind, thread_id FROM channel_conversations WHERE channel=? AND conversation_id=?",
            (channel, conversation_id),
        ).fetchone()
        return (row[0], row[1]) if row else None
