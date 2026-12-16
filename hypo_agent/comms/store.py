"""通信记录、幂等索引及待处理工作共用 Core 的 SQLite 事务。"""
import hashlib
import json

from hypo_agent.gate.secrets import redact_secrets

from .models import Inquiry


def safe(value):
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [safe(item) for item in value]
    if isinstance(value, dict):
        return {key: safe(item) for key, item in value.items()}
    return value


class CommsStore:
    def __init__(self, store):
        self.db = store.db
        self.transaction = store.transaction

    def read(self, key):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def write(self, key, value):
        self.db.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, json.dumps(value, ensure_ascii=False)))

    def delete(self, key):
        self.db.execute("DELETE FROM meta WHERE key=?", (key,))

    def get(self, inquiry_id):
        data = self.read("comms_inq:" + inquiry_id)
        return Inquiry.model_validate(data) if data else None

    def put(self, inquiry):
        self.write("comms_inq:" + inquiry.id, safe(inquiry.model_dump(mode="json")))

    @staticmethod
    def idem_key(value, *, scope="ask"):
        return "comms_idem:" + scope + ":" + hashlib.sha256(value.encode()).hexdigest()

    def list(self, *, status=None, session_id=None, place_key=None, limit=None, offset=0):
        filters = ["key >= 'comms_inq:'", "key < 'comms_inq;'"]
        params = []
        for field, value in (("status", status), ("caller.session_id", session_id)):
            if value is not None:
                filters.append("json_extract(value, ?) = ?")
                params.extend(("$." + field, value))
        if place_key is not None:
            filters.append("json_extract(value, '$.resolved_place_key') = ?")
            params.append(place_key)
        condition = " AND ".join(filters)
        total = self.db.execute("SELECT count(*) FROM meta WHERE " + condition, params).fetchone()[0]
        rows = self.db.execute(
            "SELECT value FROM meta WHERE " + condition
            + " ORDER BY julianday(json_extract(value, '$.created_at')) DESC, key DESC LIMIT ? OFFSET ?",
            (*params, -1 if limit is None else limit, offset),
        )
        return [Inquiry.model_validate_json(row[0]) for row in rows], total

    def work(self):
        rows = self.db.execute("SELECT key FROM meta WHERE key >= 'comms_work:' AND key < 'comms_work;'")
        return [row[0].removeprefix("comms_work:") for row in rows]

    def waiting_at(self, place_key):
        rows = self.db.execute("""
            SELECT meta.value FROM meta
            WHERE key >= 'comms_inq:' AND key < 'comms_inq;'
              AND json_extract(meta.value, '$.status') = 'waiting_reply'
              AND EXISTS (
                SELECT 1 FROM json_each(meta.value, '$.notices') AS notice
                WHERE json_extract(notice.value, '$.place_key') = ?
              )
            ORDER BY key DESC
            """, (place_key,))
        return [Inquiry.model_validate_json(row[0]) for row in rows]
