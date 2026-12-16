from hypo_agent import schema as s

# 新模块只能加查询，不另建对象表。data 是完整公共模型，索引用生成列。
TABLES = {
    "events": (s.Event, "id"), "batches": (s.Batch, "id"),
    "journal": (s.JournalEntry, "id"), "deliveries": (s.Delivery, "id"),
    "sends": (s.SendRequest, "id"), "asks": (s.Ask, "id"),
    "tasks": (s.Task, "id"), "cap_calls": (s.CapCall, "id"),
    "digest": (s.DigestItem, "snd_id"),
    "schedule_state": (s.ScheduleState, "id"),
    "session_cursors": (s.SessionCursor, "id"),
    "persons": (s.Person, "id"), "nodes": (s.NodeCard, "id"),
    "rules": (s.Rule, "info_class"), "places": (s.PlaceCard, "place_key"),
    "quotes": (s.Quote, "id"), "objects": (s.ObjectCard, "id"),
    "guides": (s.Guide, "id"), "state_refs": (s.StateRef, "id"),
    "files": (s.FileRef, "id"),
}

DDL = """
CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY);
INSERT OR IGNORE INTO schema_version VALUES(1);
CREATE TABLE IF NOT EXISTS history(
  table_name TEXT NOT NULL, object_id TEXT NOT NULL, version INTEGER NOT NULL,
  data TEXT NOT NULL, PRIMARY KEY(table_name, object_id, version));
CREATE TABLE IF NOT EXISTS tool_results(
  key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS config_versions(
  version INTEGER PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS followup_index(
  key TEXT PRIMARY KEY, status TEXT NOT NULL, due_at REAL NOT NULL, place_key TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_followup_index_due ON followup_index(status, due_at);
CREATE INDEX IF NOT EXISTS ix_followup_index_place ON followup_index(status, place_key);
"""

SCHEMA_VERSION = 2

# 没回就催候选的索引：只收还在等的，和到期后还没记到回复的；回复、取消后移出，
# 到期超过 24 小时的由计时检查清理。meta 里的完整记录仍是唯一事实源。
FOLLOWUP_INDEX_FILL = """
INSERT OR REPLACE INTO followup_index(key, status, due_at, place_key)
SELECT substr(key, length('followup:') + 1), json_extract(value,'$.status'),
       julianday(json_extract(value,'$.due_at')), json_extract(value,'$.place_key')
FROM meta WHERE key GLOB 'followup:*' AND (json_extract(value,'$.status') = 'waiting'
  OR (json_extract(value,'$.status') IN ('overdue','lapsed') AND json_extract(value,'$.replied_at') IS NULL))
"""

MIGRATIONS = {
    # 2：新增 followup_index，启动时按 meta 回填。
    2: FOLLOWUP_INDEX_FILL,
}
