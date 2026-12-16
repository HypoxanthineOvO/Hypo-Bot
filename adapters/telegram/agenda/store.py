"""Private presentation state and delivery receipts. Works owns the plan."""
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3

TICKET_TTL = 48 * 3600
TICKET_REFRESH = 18 * 3600
TOKEN = re.compile(r"ag:[A-Za-z0-9_-]{22}")
MAX_DELIVERY_ATTEMPTS = 3
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class LiveCard:
    message_id: int
    view: dict
    signature: str
    updated: float


class AgendaStore:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS ag_tickets(
                token TEXT PRIMARY KEY, scope TEXT NOT NULL, message_id INTEGER NOT NULL,
                payload TEXT NOT NULL, expires REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS ag_ticket_message ON ag_tickets(scope, message_id);
            CREATE INDEX IF NOT EXISTS ag_ticket_expiry ON ag_tickets(expires);
            CREATE TABLE IF NOT EXISTS ag_live_cards(
                scope TEXT NOT NULL, day TEXT NOT NULL, message_id INTEGER NOT NULL,
                view TEXT NOT NULL, signature TEXT NOT NULL, updated REAL NOT NULL,
                PRIMARY KEY(scope, day)
            );
            CREATE TABLE IF NOT EXISTS ag_deliveries(
                scope TEXT NOT NULL, slot TEXT NOT NULL, state TEXT NOT NULL,
                message_id INTEGER, updated REAL NOT NULL, archive TEXT, pending_edit TEXT,
                PRIMARY KEY(scope, slot)
            );
            CREATE INDEX IF NOT EXISTS ag_delivered_message ON ag_deliveries(scope, message_id);
            CREATE TABLE IF NOT EXISTS ag_snoozes(
                scope TEXT NOT NULL, slot TEXT NOT NULL, ref TEXT NOT NULL,
                starts TEXT NOT NULL, due REAL NOT NULL, PRIMARY KEY(scope, slot)
            );
            UPDATE ag_deliveries SET state='uncertain' WHERE state='sending';
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(ag_deliveries)")}
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if "attempts" not in columns:
                self.db.execute("ALTER TABLE ag_deliveries ADD COLUMN attempts INTEGER NOT NULL DEFAULT 1")
            if "retry_at" not in columns:
                self.db.execute("ALTER TABLE ag_deliveries ADD COLUMN retry_at REAL")
            if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
                # Older retry rows cannot establish that the first send never reached Telegram.
                migrated = self.db.execute("""UPDATE ag_deliveries SET state='uncertain', retry_at=NULL
                    WHERE state='retry'""").rowcount
                self.db.execute("PRAGMA user_version = 1")
                if migrated:
                    log.warning("agenda_delivery_migrated reason=legacy_retry_unconfirmed count=%d", migrated)

    def close(self):
        self.db.close()

    @staticmethod
    def new_token():
        return "ag:" + secrets.token_urlsafe(16)

    def ticket(self, scope, message_id, token, now):
        if not isinstance(token, str) or TOKEN.fullmatch(token) is None:
            return None
        row = self.db.execute(
            """SELECT payload FROM ag_tickets
               WHERE scope=? AND message_id=? AND token=? AND expires>? AND used=0""",
            (scope, message_id, token, now),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def use_ticket(self, token):
        with self.db:
            self.db.execute("UPDATE ag_tickets SET used=1 WHERE token=?", (token,))

    def reply_view(self, scope, message_id, day, index, now):
        rows = self.db.execute("SELECT payload FROM ag_tickets WHERE scope=? AND message_id=? AND expires>?",
                               (scope, message_id, now))
        for (body,) in rows:
            action = json.loads(body)
            if action.get("number") == index and action.get("anchor") == day:
                return action["view"]
        return None

    def _clear_tickets(self, scope, message_id):
        self.db.execute("DELETE FROM ag_tickets WHERE scope=? AND message_id=?", (scope, message_id))

    def live(self, scope, day):
        row = self.db.execute(
            "SELECT message_id, view, signature, updated FROM ag_live_cards WHERE scope=? AND day=?",
            (scope, day),
        ).fetchone()
        if row:
            message_id, view, signature, updated = row
            return LiveCard(message_id, json.loads(view), signature, updated)
        return None

    def forget(self, scope, day, message_id):
        with self.db:
            self.db.execute("DELETE FROM ag_live_cards WHERE scope=? AND day=? AND message_id=?",
                            (scope, day, message_id))
            self._clear_tickets(scope, message_id)

    def prune(self, scope, day, now):
        with self.db:
            self.db.execute("DELETE FROM ag_live_cards WHERE scope=? AND day<?", (scope, day))
            self.db.execute("DELETE FROM ag_tickets WHERE expires<=?", (now,))
            self.db.execute("DELETE FROM ag_deliveries WHERE scope=? AND slot LIKE 'manual:%' AND updated<? AND archive IS NULL",
                            (scope, now - TICKET_TTL))
            expired = self.db.execute(
                "UPDATE ag_deliveries SET state='failed', retry_at=NULL WHERE scope=? AND state='retry' AND updated<?",
                (scope, now - TICKET_TTL),
            ).rowcount
            if expired:
                log.warning("agenda_delivery_expired reason=retry_ttl count=%d", expired)

    def reserve(self, scope, slot, now):
        with self.db:
            row = self.db.execute(
                """INSERT INTO ag_deliveries(scope, slot, state, updated)
                   VALUES (?, ?, 'sending', ?)
                   ON CONFLICT(scope, slot) DO UPDATE SET state='sending', updated=excluded.updated,
                       attempts=ag_deliveries.attempts+1, retry_at=NULL
                   WHERE ag_deliveries.state='retry' AND ag_deliveries.retry_at<=excluded.updated""",
                (scope, slot, now),
            )
            return bool(row.rowcount)

    def delivery_state(self, scope, slot):
        row = self.db.execute("SELECT state FROM ag_deliveries WHERE scope=? AND slot=?",
                              (scope, slot)).fetchone()
        return row[0] if row else None

    def fail_delivery(self, scope, slot, state, *, retry_at=None, rate_limited=False):
        with self.db:
            row = self.db.execute(
                """UPDATE ag_deliveries SET
                    state=CASE WHEN ? IS NOT NULL AND (attempts<? OR ?) THEN 'retry' ELSE ? END,
                    retry_at=?, attempts=attempts-?
                   WHERE scope=? AND slot=? RETURNING state""",
                (retry_at, MAX_DELIVERY_ATTEMPTS, rate_limited, state, retry_at, rate_limited, scope, slot),
            ).fetchone()
        return row[0]

    def display(self, scope, message_id, now, tickets, *, live=None, slot=None, archive=None):
        with self.db:
            self._clear_tickets(scope, message_id)
            self.db.executemany(
                "INSERT INTO ag_tickets(token, scope, message_id, payload, expires) VALUES (?, ?, ?, ?, ?)",
                ((token, scope, message_id, json.dumps(action, ensure_ascii=False), now + TICKET_TTL)
                 for token, action in tickets),
            )
            if live is not None:
                day, view, signature = live
                self.db.execute(
                    "INSERT OR REPLACE INTO ag_live_cards VALUES (?, ?, ?, ?, ?, ?)",
                    (scope, day, message_id, json.dumps(view), signature, now),
                )
            if slot is not None:
                self.db.execute(
                    """UPDATE ag_deliveries SET state='sent', message_id=?, updated=?, archive=?
                       WHERE scope=? AND slot=?""", (message_id, now, archive, scope, slot),
                )

    def archives(self, scope):
        return self.db.execute(
            """SELECT slot, archive FROM ag_deliveries WHERE scope=? AND archive IS NOT NULL
               ORDER BY updated LIMIT 20""", (scope,),
        ).fetchall()

    def archive_accepted(self, scope, slot):
        with self.db:
            self.db.execute("UPDATE ag_deliveries SET archive=NULL WHERE scope=? AND slot=?", (scope, slot))

    def close_reminder(self, scope, message_id, summary, notice):
        with self.db:
            self._clear_tickets(scope, message_id)
            self.db.execute(
                "UPDATE ag_deliveries SET pending_edit=? WHERE scope=? AND message_id=?",
                (json.dumps((summary, notice), ensure_ascii=False), scope, message_id),
            )

    def pending_edits(self, scope):
        rows = self.db.execute(
            """SELECT message_id, pending_edit FROM ag_deliveries WHERE scope=? AND pending_edit IS NOT NULL
               ORDER BY updated LIMIT 20""", (scope,),
        ).fetchall()
        return [(message_id, *json.loads(edit)) for message_id, edit in rows]

    def edit_accepted(self, scope, message_id):
        with self.db:
            self.db.execute("UPDATE ag_deliveries SET pending_edit=NULL WHERE scope=? AND message_id=?",
                            (scope, message_id))

    def add_snooze(self, scope, message_id, slot, ref, starts, due):
        with self.db:
            self.db.execute("INSERT INTO ag_snoozes VALUES (?, ?, ?, ?, ?)", (scope, slot, ref, starts, due))
            self._clear_tickets(scope, message_id)

    def due_snoozes(self, scope, now):
        return self.db.execute(
            "SELECT slot, ref, starts, due FROM ag_snoozes WHERE scope=? AND due<=? ORDER BY due",
            (scope, now),
        ).fetchall()

    def remove_snooze(self, scope, slot):
        with self.db:
            self.db.execute("DELETE FROM ag_snoozes WHERE scope=? AND slot=?", (scope, slot))
