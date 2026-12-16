"""SQLite state shared by intake and outbound sends."""
from contextlib import contextmanager
from dataclasses import dataclass


@dataclass(frozen=True)
class SendRecord:
    state: str
    message_id: str | None
    error_code: str | None
    fingerprint: str
    next_part: int
    place_id: str
    trigger_id: str | None
    reference: str | None
    total_parts: int | None


@dataclass(frozen=True)
class ReplyContext:
    message_id: str
    refidx: str | None
    received_at: float
    count: int

    def active(self, now, ttl):
        return 0 <= now - self.received_at < min(ttl, 3600)


class QQBotLedger:
    def __init__(self, store, channel_id):
        self.db, self.channel_id = store.db, channel_id
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS qqbot_reply_context(
                channel_id TEXT NOT NULL, place_id TEXT NOT NULL, last_msg_id TEXT NOT NULL,
                last_refidx TEXT, received_at REAL NOT NULL, reply_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(channel_id, place_id)
            );
            CREATE TABLE IF NOT EXISTS qqbot_sends(
                channel_id TEXT NOT NULL, snd_id TEXT NOT NULL, place_id TEXT NOT NULL,
                state TEXT NOT NULL, channel_message_id TEXT, sent_at TEXT, error_code TEXT,
                PRIMARY KEY(channel_id, snd_id)
            );
            CREATE TABLE IF NOT EXISTS qqbot_group_names(
                group_openid TEXT PRIMARY KEY, group_name TEXT NOT NULL, updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS qqbot_places(
                place_id TEXT PRIMARY KEY, kind TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS qqbot_send_progress(
                channel_id TEXT NOT NULL, snd_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                next_part INTEGER NOT NULL DEFAULT 0, trigger_id TEXT, reference TEXT, total_parts INTEGER,
                PRIMARY KEY(channel_id, snd_id)
            );
            CREATE TABLE IF NOT EXISTS qqbot_messages(
                channel_id TEXT NOT NULL, place_id TEXT NOT NULL, msg_id TEXT NOT NULL,
                ref_idx TEXT, ref_msg_idx TEXT, received_at REAL NOT NULL, reply_count INTEGER DEFAULT 0,
                passive INTEGER NOT NULL, member_id TEXT,
                PRIMARY KEY(channel_id,place_id,msg_id)
            );
            INSERT OR IGNORE INTO qqbot_messages
                (channel_id,place_id,msg_id,ref_idx,received_at,reply_count,passive)
                SELECT channel_id,place_id,last_msg_id,last_refidx,received_at,reply_count,1
                FROM qqbot_reply_context;
            CREATE INDEX IF NOT EXISTS ix_qqbot_context
                ON qqbot_messages(channel_id,place_id,passive,received_at);
            CREATE INDEX IF NOT EXISTS ix_qqbot_ref ON qqbot_messages(channel_id,place_id,ref_idx);
            CREATE INDEX IF NOT EXISTS ix_qqbot_member ON qqbot_messages(channel_id,place_id,member_id);
            CREATE TABLE IF NOT EXISTS qqbot_parts(
                channel_id TEXT NOT NULL, snd_id TEXT NOT NULL, part INTEGER NOT NULL, message_id TEXT NOT NULL,
                ref_idx TEXT, sent_at TEXT NOT NULL, mentions_applied INTEGER NOT NULL, recalled_at TEXT,
                PRIMARY KEY(channel_id,snd_id,part)
            );
            CREATE TABLE IF NOT EXISTS qqbot_gateway(
                channel_id TEXT PRIMARY KEY, session_id TEXT, seq INTEGER, bot_id TEXT
            );
            CREATE TABLE IF NOT EXISTS qqbot_group_state(
                group_openid TEXT PRIMARY KEY, joined INTEGER, retry_at REAL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS qqbot_media(
                channel_id TEXT, dedup_key TEXT, attachment_key TEXT, size INTEGER,
                PRIMARY KEY(channel_id,dedup_key,attachment_key)
            );
            CREATE INDEX IF NOT EXISTS ix_qqbot_sends_sent_at ON qqbot_sends(channel_id, sent_at);
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(qqbot_send_progress)")}
        if "total_parts" not in columns:
            with self.transaction():
                for name, sql_type in (("trigger_id", "TEXT"), ("reference", "TEXT"), ("total_parts", "INTEGER")):
                    self.db.execute(f"ALTER TABLE qqbot_send_progress ADD COLUMN {name} {sql_type}")
                # The legacy ledger retained only the last confirmed platform ID.
                self.db.execute("""
                    INSERT OR IGNORE INTO qqbot_parts
                    SELECT s.channel_id,s.snd_id,p.next_part,s.channel_message_id,NULL,s.sent_at,0,NULL
                    FROM qqbot_sends s JOIN qqbot_send_progress p USING(channel_id,snd_id)
                    WHERE p.next_part>0 AND s.channel_message_id IS NOT NULL AND s.sent_at IS NOT NULL
                """)
                self.db.execute("""
                    UPDATE qqbot_send_progress SET total_parts=next_part
                    WHERE (channel_id,snd_id) IN (SELECT channel_id,snd_id FROM qqbot_sends WHERE state='sent')
                """)
        self.db.execute("UPDATE qqbot_sends SET state='unknown' WHERE channel_id=? AND state='sending'",
                        (self.channel_id,))

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def existing_event(self, key):
        return self.db.execute("SELECT event FROM pending WHERE channel=? AND dedup_key=?",
                               (self.channel_id, key)).fetchone()

    def upgrade_mention(self, key):
        self.db.execute(
            "UPDATE pending SET event=json_set(event,'$.mentions_assistant',json('true')), "
            "accepted=0, accepted_at=NULL WHERE channel=? AND dedup_key=? "
            "AND NOT json_extract(event,'$.mentions_assistant')", (self.channel_id, key),
        )

    def observe_place(self, place_id, kind):
        self.db.execute("INSERT OR IGNORE INTO qqbot_places VALUES(?,?)", (place_id, kind))

    def place_kind(self, place_id):
        row = self.db.execute("SELECT kind FROM qqbot_places WHERE place_id=?", (place_id,)).fetchone()
        return row[0] if row else None

    def group_name(self, group_openid):
        row = self.db.execute("SELECT group_name FROM qqbot_group_names WHERE group_openid=?",
                              (group_openid,)).fetchone()
        return row[0] if row else ""

    def set_group_name(self, place_id, name, received_at):
        self.db.execute("""
            INSERT INTO qqbot_group_names VALUES(?,?,?)
            ON CONFLICT(group_openid) DO UPDATE SET
                group_name=excluded.group_name, updated_at=excluded.updated_at
        """, (place_id, name, received_at))

    def group_refresh_due(self, place, now, ttl):
        row = self.db.execute("""
            SELECT updated_at FROM qqbot_group_names WHERE group_openid=?
        """, (place,)).fetchone()
        retry = self.db.execute("SELECT retry_at FROM qqbot_group_state WHERE group_openid=?", (place,)).fetchone()
        return (not row or row[0] + ttl <= now) and (not retry or retry[0] <= now)

    def group_backoff(self, place, until):
        self.db.execute("""
            INSERT INTO qqbot_group_state(group_openid,retry_at) VALUES(?,?)
            ON CONFLICT(group_openid) DO UPDATE SET retry_at=excluded.retry_at
        """, (place, until))

    def membership(self, place, joined):
        self.db.execute("""
            INSERT INTO qqbot_group_state(group_openid,joined) VALUES(?,?)
            ON CONFLICT(group_openid) DO UPDATE SET joined=excluded.joined
        """, (place, joined))
        if not joined:
            self.db.execute("UPDATE qqbot_messages SET passive=0,member_id=NULL WHERE channel_id=? AND place_id=?",
                            (self.channel_id, place))

    def joined(self, place):
        row = self.db.execute("SELECT joined FROM qqbot_group_state WHERE group_openid=?", (place,)).fetchone()
        return bool(row[0]) if row and row[0] is not None else None

    def gateway(self):
        return self.db.execute("SELECT session_id,seq,bot_id FROM qqbot_gateway WHERE channel_id=?",
                               (self.channel_id,)).fetchone()

    def save_gateway(self, session_id, seq, bot_id):
        self.db.execute("INSERT OR REPLACE INTO qqbot_gateway VALUES(?,?,?,?)",
                        (self.channel_id, session_id, seq, bot_id))

    def saved_media(self, key):
        return dict(self.db.execute("SELECT attachment_key,size FROM qqbot_media WHERE channel_id=? AND dedup_key=?",
                                    (self.channel_id, key)))

    def save_media(self, key, media):
        self.db.executemany("INSERT OR IGNORE INTO qqbot_media VALUES(?,?,?,?)",
                            [(self.channel_id, key, identity, part.size) for identity, part in media if part.path])

    def observe_message(self, place_id, msg_id, refidx, received_at, *, passive=True, member=None, reply=None):
        self.db.execute("""
            INSERT INTO qqbot_messages(channel_id,place_id,msg_id,ref_idx,received_at,passive,member_id,ref_msg_idx)
            VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(channel_id,place_id,msg_id) DO UPDATE SET
                ref_idx=coalesce(ref_idx,excluded.ref_idx), ref_msg_idx=coalesce(ref_msg_idx,excluded.ref_msg_idx),
                member_id=coalesce(member_id,excluded.member_id)
        """, (self.channel_id, place_id, msg_id, refidx, received_at, passive, member, reply))

    def known_member(self, place, member):
        return self.db.execute("""
            SELECT 1 FROM qqbot_messages WHERE channel_id=? AND place_id=? AND member_id=? LIMIT 1
        """, (self.channel_id, place, member)).fetchone() is not None

    def message_for_index(self, place, index):
        row = self.db.execute("""
            SELECT msg_id FROM qqbot_messages WHERE channel_id=? AND place_id=? AND ref_idx=?
            ORDER BY rowid DESC LIMIT 1
        """, (self.channel_id, place, index)).fetchone()
        return row[0] if row else None

    def reference(self, place, message_id):
        row = self.db.execute("""
            SELECT ref_idx FROM qqbot_messages WHERE channel_id=? AND place_id=? AND msg_id=?
        """, (self.channel_id, place, message_id)).fetchone()
        return row[0] if row else None

    def reply_context(self, place_id, msg_id=None):
        query = """SELECT msg_id,ref_idx,received_at,reply_count FROM qqbot_messages
                   WHERE channel_id=? AND place_id=? AND passive=1"""
        if msg_id is None:
            row = self.db.execute(query + " ORDER BY received_at DESC,rowid DESC LIMIT 1",
                                  (self.channel_id, place_id)).fetchone()
        else:
            row = self.db.execute(query + " AND msg_id=?", (self.channel_id, place_id, msg_id)).fetchone()
        return ReplyContext(*row) if row else None

    def set_reply_count(self, place_id, msg_id, count):
        self.db.execute("""
            UPDATE qqbot_messages SET reply_count=?
            WHERE channel_id=? AND place_id=? AND msg_id=?
        """, (count, self.channel_id, place_id, msg_id))

    def send_record(self, snd_id):
        row = self.db.execute("""
            SELECT s.state,s.channel_message_id,s.error_code,p.fingerprint,p.next_part,
                   s.place_id,p.trigger_id,p.reference,p.total_parts
            FROM qqbot_sends s JOIN qqbot_send_progress p USING(channel_id,snd_id)
            WHERE s.channel_id=? AND s.snd_id=?
        """, (self.channel_id, snd_id)).fetchone()
        return SendRecord(*row) if row else None

    def submit(self, snd_id, place_id, fingerprint, trigger_id, reference, total):
        with self.transaction():
            self.db.execute("""
                INSERT INTO qqbot_sends(channel_id,snd_id,place_id,state) VALUES(?,?,?,'ready')
            """, (self.channel_id, snd_id, place_id))
            self.db.execute("""
                INSERT INTO qqbot_send_progress(channel_id,snd_id,fingerprint,trigger_id,reference,total_parts)
                VALUES(?,?,?,?,?,?)
            """, (self.channel_id, snd_id, fingerprint, trigger_id, reference, total))

    def set_state(self, snd_id, state, error_code=None):
        self.db.execute("UPDATE qqbot_sends SET state=?,error_code=? WHERE channel_id=? AND snd_id=?",
                        (state, error_code, self.channel_id, snd_id))

    def confirm(self, snd_id, place, receipt, sent_at, next_part, done, mentions_applied):
        with self.transaction():
            self.db.execute("""
                UPDATE qqbot_sends SET state=?,channel_message_id=?,sent_at=?,error_code=NULL
                WHERE channel_id=? AND snd_id=?
            """, ("sent" if done else "ready", receipt.message_id, sent_at.isoformat(), self.channel_id, snd_id))
            self.db.execute("""
                UPDATE qqbot_send_progress SET next_part=? WHERE channel_id=? AND snd_id=?
            """, (next_part, self.channel_id, snd_id))

            self.db.execute("""
                INSERT INTO qqbot_parts VALUES(?,?,?,?,?,?,?,NULL)
            """, (self.channel_id, snd_id, next_part, receipt.message_id, receipt.ref_idx,
                  sent_at.isoformat(), mentions_applied))
            self.observe_message(place, receipt.message_id, receipt.ref_idx, sent_at.timestamp(), passive=False)

    def parts(self, snd_id):
        rows = self.db.execute("""
            SELECT part,message_id,ref_idx,sent_at,mentions_applied,recalled_at FROM qqbot_parts
            WHERE channel_id=? AND snd_id=? ORDER BY part
        """, (self.channel_id, snd_id))
        return [dict(part=n, message_id=mid, ref_idx=ref, sent_at=at, mentions_applied=bool(mentions),
                     recalled_at=recalled) for n, mid, ref, at, mentions, recalled in rows]

    def mark_recalled(self, snd_id, part, at):
        self.db.execute("UPDATE qqbot_parts SET recalled_at=? WHERE channel_id=? AND snd_id=? AND part=?",
                        (at, self.channel_id, snd_id, part))

    def last_sent(self):
        return self.db.execute("SELECT MAX(sent_at) FROM qqbot_sends WHERE channel_id=?",
                               (self.channel_id,)).fetchone()[0]
