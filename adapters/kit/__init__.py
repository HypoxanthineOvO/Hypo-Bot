import sqlite3
import time
from pathlib import Path
from hypo_agent.schema import *
from .push import EventPusher
from .protocol import capabilities, health


class AdapterStore:
    """适配器自己的发送记录和待读取队列，绝不打开 core.db。

    发送记录不自动清理，因而保留超过合同要求的七天。
    待收事件在明确确认前一直保留，重启后仍可读取。
    """
    def __init__(self, directory):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "adapter.db", isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS sent(
          channel TEXT NOT NULL, snd_id TEXT NOT NULL, request TEXT NOT NULL,
          message TEXT NOT NULL, PRIMARY KEY(channel,snd_id));
        CREATE INDEX IF NOT EXISTS ix_sent_channel ON sent(channel);
        CREATE TABLE IF NOT EXISTS pending(
          channel TEXT NOT NULL, dedup_key TEXT NOT NULL, event TEXT NOT NULL,
          accepted INTEGER NOT NULL DEFAULT 0, accepted_at TEXT, PRIMARY KEY(channel,dedup_key));
        CREATE INDEX IF NOT EXISTS ix_pending_channel_accepted ON pending(channel, accepted);
        CREATE TABLE IF NOT EXISTS rejected_events(
          channel TEXT NOT NULL, dedup_key TEXT NOT NULL, http_status INTEGER NOT NULL,
          rejected_at TEXT NOT NULL, PRIMARY KEY(channel,dedup_key));
        """)
        if not any(row[1] == "accepted_at" for row in self.db.execute("PRAGMA table_info(pending)")):
            self.db.execute("ALTER TABLE pending ADD COLUMN accepted_at TEXT")
        if not any(row[1] == "model_mismatch" for row in self.db.execute("PRAGMA table_info(rejected_events)")):
            self.db.execute("ALTER TABLE rejected_events ADD COLUMN model_mismatch INTEGER NOT NULL DEFAULT 0")
        self._next_pending_cleanup = 0
        self._prune_pending()

    def _prune_pending(self):
        if time.monotonic() < self._next_pending_cleanup:
            return
        # Keep the newest row per channel so existing health readers retain last_received_at.
        self.db.execute("""DELETE FROM pending WHERE accepted=1
            AND julianday(coalesce(accepted_at, json_extract(event, '$.occurred_at'))) < julianday('now', '-14 days')
            AND rowid NOT IN (SELECT MAX(rowid) FROM pending GROUP BY channel)""")
        self._next_pending_cleanup = time.monotonic() + 3600

    def send(self, channel, request):
        row = self.db.execute("SELECT request,message FROM sent WHERE channel=? AND snd_id=?",
                              (channel, request.snd_id)).fetchone()
        if row:
            if AdapterSend.model_validate_json(row[0]) != request:
                raise AgentError("duplicate", "同一发送编号的内容不一致")
            return OutboxMessage.model_validate_json(row[1])
        message = OutboxMessage(**request.model_dump(), channel_message_id=new_id("evt"), at=now())
        self.db.execute("INSERT INTO sent VALUES(?,?,?,?)",
                        (channel, request.snd_id, request.model_dump_json(), message.model_dump_json()))
        return message

    def status(self, channel, snd_id):
        row = self.db.execute("SELECT message FROM sent WHERE channel=? AND snd_id=?", (channel, snd_id)).fetchone()
        return SendStatus(state="sent", channel_message_id=OutboxMessage.model_validate_json(row[0]).channel_message_id) if row else SendStatus(state="not_seen")

    def outbox(self, channel):
        rows = self.db.execute("SELECT message FROM sent WHERE channel=? ORDER BY rowid", (channel,)).fetchall()
        return [OutboxMessage.model_validate_json(row[0]) for row in rows]

    def enqueue(self, channel, event):
        row = self.db.execute("SELECT event FROM pending WHERE channel=? AND dedup_key=?",
                              (channel, event.dedup_key)).fetchone()
        if row:
            if RawEvent.model_validate_json(row[0]) != event:
                raise AgentError("duplicate", "同一事件编号的内容不一致")
            return
        self.db.execute("INSERT INTO pending(channel,dedup_key,event) VALUES(?,?,?)",
                        (channel, event.dedup_key, event.model_dump_json()))

    def pending(self, channel, limit=None):
        self._prune_pending()
        sql = """SELECT event FROM pending p WHERE channel=? AND accepted=0
            AND NOT EXISTS (SELECT 1 FROM rejected_events r WHERE r.channel=p.channel AND r.dedup_key=p.dedup_key)
            ORDER BY rowid"""
        params = (channel,) if limit is None else (channel, int(limit))
        rows = self.db.execute(sql + ("" if limit is None else " LIMIT ?"), params).fetchall()
        return [RawEvent.model_validate_json(row[0]) for row in rows]

    def acknowledge(self, channel, keys):
        self.db.executemany("UPDATE pending SET accepted=1, accepted_at=? "
                            "WHERE channel=? AND dedup_key=? AND accepted=0",
                            [(now().isoformat(), channel, key) for key in keys])

    def reject_event(self, channel, key, status, *, model_mismatch=False):
        self.db.execute("INSERT OR IGNORE INTO rejected_events VALUES(?,?,?,?,?)",
                        (channel, key, status, now().isoformat(), model_mismatch))

    def requeue_version_rejections(self, channel, before, limit):
        return self.db.execute("""DELETE FROM rejected_events WHERE rowid IN (
            SELECT rowid FROM rejected_events WHERE channel=? AND (http_status IN (403,404,422) OR model_mismatch=1)
            AND rejected_at<=? ORDER BY rejected_at LIMIT ?)""",
            (channel, before.isoformat(), limit)).rowcount

    def close(self):
        self.db.close()
