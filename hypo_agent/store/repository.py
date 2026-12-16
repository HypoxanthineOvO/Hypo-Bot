from __future__ import annotations
import json
import logging
from typing import Generic, TypeVar
from pydantic import BaseModel
from hypo_agent.schema import AgentError

journal_log = logging.getLogger("hypo_agent.journal")

T = TypeVar("T", bound=BaseModel)
BATCH_META_PREFIXES = ("judge", "judge_probes", "judge_attempts", "attempts")
GLOB_ESCAPE = str.maketrans({"[": "[[]", "*": "[*]", "?": "[?]"})


class Repository(Generic[T]):
    def __init__(self, store, table: str, model: type[T], key: str):
        self.store, self.table, self.model, self.key = store, table, model, key

    def get(self, id: str) -> T | None:
        row = self.store.db.execute(
            f"SELECT data FROM {self.table} WHERE id=?", (id,)).fetchone()
        return self.model.model_validate_json(row[0]) if row else None

    def get_many(self, ids):
        ids = list(ids)
        if not ids:
            return {}
        rows = self.store.db.execute(f"SELECT id, data FROM {self.table} WHERE id IN "
            "(SELECT value FROM json_each(?))", (json.dumps(ids),))
        return {id: self.model.model_validate_json(data) for id, data in rows}

    def require_many(self, ids):
        ids = list(ids)
        rows = self.get_many(ids)
        if any(id not in rows for id in ids):
            raise AgentError("not_found", "记录不存在")
        return [rows[id] for id in ids]

    def require(self, id: str) -> T:
        value = self.get(id)
        if value is None:
            raise AgentError("not_found", "记录不存在")
        return value

    def list(self, *, status=None, status_in=None, trace_id=None, limit=10000, offset=0, **filters) -> list[T]:
        conditions, values = [], []
        if status_in is not None:
            if "status" not in self.model.model_fields:
                raise ValueError("此类记录没有 status 字段")
            states = list(status_in)
            if not states:
                return []
            conditions.append("json_extract(data,'$.status') IN (" + ",".join("?" for _ in states) + ")")
            values.extend(states)
        for key, value in dict(status=status, trace_id=trace_id, **filters).items():
            if value is None:
                continue
            if key not in self.model.model_fields:
                raise ValueError(f"未知筛选字段：{key}")
            # The validated model field must be literal to match SQLite expression indexes.
            conditions.append(f"json_extract(data,'$.{key}') = ?")
            values.append(value)
        clause = " WHERE " + " AND ".join(conditions) if conditions else ""
        rows = self.store.db.execute(
            f"SELECT data FROM {self.table}{clause} ORDER BY rowid LIMIT ? OFFSET ?",
            (*values, -1 if limit is None else limit, offset)).fetchall()
        return [self.model.model_validate_json(r[0]) for r in rows]

    def put(self, obj: T, journal=None) -> T:
        obj = self.model.model_validate(obj.model_dump())
        if self.table == "journal":
            obj = self.store.sanitize_journal(obj)
        id, data = str(getattr(obj, self.key)), obj.model_dump_json()
        with self.store.transaction():
            db = self.store.db
            if self.table == "persons" and obj.is_owner and db.execute(
                    "SELECT 1 FROM persons WHERE id <> ? AND json_extract(data,'$.is_owner') = 1 LIMIT 1",
                    (id,)).fetchone():
                raise AgentError("invalid_request", "全库只能有一位本人")
            if self.table in ("journal", "events", "objects", "guides"):
                inserted = db.execute(f"INSERT INTO {self.table}(id,data) VALUES(?,?) "
                                      "ON CONFLICT(id) DO NOTHING", (id, data)).rowcount
                if not inserted:
                    old = self.require(id)
                    if self.table == "journal":
                        if old != obj:
                            raise AgentError("forbidden", "流水账只能追加")
                        return old
                    if self.table == "events":
                        if any(getattr(old, field) != getattr(obj, field)
                               for field in self.model.model_fields if field != "enrich"):
                            raise AgentError("forbidden", "事件除 enrich 外不可修改")
                        if old.enrich.mentions_assistant:
                            obj.enrich.mentions_assistant = True
                        if old.enrich != obj.enrich:
                            db.execute("UPDATE events SET data=json_set(data,'$.enrich',json(?)) WHERE id=?",
                                       (obj.enrich.model_dump_json(), id))
                    elif old != obj:
                        db.execute("INSERT OR IGNORE INTO history VALUES(?,?,?,?)",
                                   (self.table, id, old.version, old.model_dump_json()))
                        db.execute(f"UPDATE {self.table} SET data=? WHERE id=?", (data, id))
            else:
                db.execute(f"INSERT INTO {self.table}(id,data) VALUES(?,?) "
                           "ON CONFLICT(id) DO UPDATE SET data=excluded.data", (id, data))
            if self.table == "batches" and obj.status in ("done", "failed"):
                self.store.db.execute("DELETE FROM meta WHERE key IN (?, ?, ?)",
                                      (f"retry:{id}", f"unjudged:{id}", f"paired_duplicates:{id}"))
                self.store.db.executemany("DELETE FROM meta WHERE key GLOB ?",
                    ((f"{prefix}:{id.translate(GLOB_ESCAPE)}:*",) for prefix in BATCH_META_PREFIXES))
            if journal:
                self.store.journal.put(journal)
        if self.table == "journal":
            level = logging.WARNING if obj.outcome == "failed" or obj.action == "error" else logging.INFO
            journal_log.log(level, "module=%s action=%s outcome=%s trace=%s entry=%s %s",
                            obj.module, obj.action, obj.outcome, obj.trace_id, obj.id, obj.summary)
        return obj

    def history(self, id: str) -> list[T]:
        rows = self.store.db.execute(
            "SELECT data FROM history WHERE table_name=? AND object_id=? ORDER BY version",
            (self.table, id)).fetchall()
        return [self.model.model_validate_json(r[0]) for r in rows]
