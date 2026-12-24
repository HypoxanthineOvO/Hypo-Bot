"""QQ 专用持久状态，与 kit 的待送队列共用连接。"""
import json
import time


class QQState:
    def __init__(self, db):
        self.db = db
        db.execute("""CREATE TABLE IF NOT EXISTS qq_baselines(
            channel TEXT, account TEXT, cursor TEXT NOT NULL, PRIMARY KEY(channel, account))""")
        db.execute("""CREATE TABLE IF NOT EXISTS qq_fallback(
            channel TEXT PRIMARY KEY, started REAL NOT NULL, recovered REAL)""")

        db.execute("""CREATE TABLE IF NOT EXISTS qq_sends(
            channel TEXT, snd_id TEXT, plan TEXT NOT NULL, PRIMARY KEY(channel, snd_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS qq_pending_attachments(
            channel TEXT NOT NULL,
            account TEXT NOT NULL,
            conversation_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            source_id TEXT NOT NULL,
            place TEXT NOT NULL,
            sender TEXT NOT NULL,
            from_self INTEGER NOT NULL,
            occurred_at TEXT NOT NULL,
            downloaded_ids TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_retry_at REAL NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY(channel, message_id))""")
        db.execute("""CREATE INDEX IF NOT EXISTS ix_qq_pending_attachments_due
            ON qq_pending_attachments(next_retry_at)""")

    def load_plan(self, channel, snd_id):
        row = self.db.execute("SELECT plan FROM qq_sends WHERE channel=? AND snd_id=?",
                              (channel, snd_id)).fetchone()
        return json.loads(row[0]) if row else None

    def save_plan(self, channel, snd_id, plan):
        self.db.execute("""INSERT INTO qq_sends VALUES(?,?,?) ON CONFLICT(channel,snd_id)
            DO UPDATE SET plan=excluded.plan""", (channel, snd_id, json.dumps(plan, ensure_ascii=False)))

    def baselines(self):
        return {(channel, account): cursor for channel, account, cursor in
                self.db.execute("SELECT channel,account,cursor FROM qq_baselines")}

    def update_fallback(self, channel, online):
        now = time.time()
        if online:
            self.db.execute("UPDATE qq_fallback SET recovered=? WHERE channel=? AND recovered IS NULL",
                            (now, channel))
        else:
            self.db.execute("""INSERT INTO qq_fallback VALUES(?,?,NULL) ON CONFLICT(channel)
                DO UPDATE SET started=excluded.started,recovered=NULL WHERE recovered IS NOT NULL""",
                (channel, now))

    def during_outage(self, channel, stamp, window):
        row = self.db.execute("SELECT started,recovered FROM qq_fallback WHERE channel=?", (channel,)).fetchone()
        now = time.time()
        return bool(row and window and max(row[0], now) - window <= stamp <= (row[1] or now))

    def upsert_pending_attachment(self, record):
        self.db.execute("""INSERT INTO qq_pending_attachments(
                channel, account, conversation_id, message_id, source_id,
                place, sender, from_self, occurred_at, downloaded_ids,
                attempts, next_retry_at, created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(channel, message_id) DO UPDATE SET
                account=excluded.account,
                conversation_id=excluded.conversation_id,
                source_id=excluded.source_id,
                place=excluded.place,
                sender=excluded.sender,
                from_self=excluded.from_self,
                occurred_at=excluded.occurred_at,
                downloaded_ids=excluded.downloaded_ids,
                attempts=excluded.attempts,
                next_retry_at=excluded.next_retry_at""",
            (record["channel"], record["account"], record["conversation_id"],
             record["message_id"], record["source_id"], record["place"],
             record["sender"], record["from_self"], record["occurred_at"],
             record["downloaded_ids"], record["attempts"], record["next_retry_at"],
             record["created_at"]))

    def due_pending_attachments(self, now, limit):
        return self.db.execute("""SELECT channel, account, conversation_id, message_id, source_id,
                place, sender, from_self, occurred_at, downloaded_ids,
                attempts, next_retry_at, created_at
            FROM qq_pending_attachments
            WHERE next_retry_at<=?
            ORDER BY next_retry_at, created_at
            LIMIT ?""", (now, limit)).fetchall()

    def update_pending_attachment(self, channel, message_id, *, downloaded_ids, attempts, next_retry_at):
        self.db.execute("""UPDATE qq_pending_attachments
            SET downloaded_ids=?, attempts=?, next_retry_at=?
            WHERE channel=? AND message_id=?""",
            (downloaded_ids, attempts, next_retry_at, channel, message_id))

    def delete_pending_attachment(self, channel, message_id):
        self.db.execute("DELETE FROM qq_pending_attachments WHERE channel=? AND message_id=?",
                        (channel, message_id))
