"""Derived send times. Refresh inside the mutating statement, including archive deletes."""
from .timeline import SEND_BASE_PLACE, SEND_PLACE, SEND_TIME, SEND_TOPIC

# A4 (live or archived) takes precedence over E4. Keep the original timestamp for
# exact comparisons and use julianday only as an index key.
_PROJECT = f"""
    INSERT INTO send_index(snd_id, status, place, base_place, topic, at, confirmed)
    SELECT s.id, json_extract(s.data,'$.status'), {SEND_PLACE}, {SEND_BASE_PLACE}, {SEND_TOPIC},
           {SEND_TIME},
           EXISTS (SELECT 1 FROM journal j WHERE json_extract(j.data,'$.refs.snd_id') = +s.id
                   AND json_extract(j.data,'$.module') = 'A4'
                   AND json_extract(j.data,'$.action') = 'send' AND json_extract(j.data,'$.outcome') = 'ok')
           OR EXISTS (SELECT 1 FROM meta WHERE key = 'send_time_a4:' || s.id)
    FROM sends s LEFT JOIN meta route ON route.key = 'send_route:' || s.id
                 LEFT JOIN meta topic ON topic.key = 'outbound_topic:' || s.id
"""
_REFRESH = _PROJECT + """
    WHERE s.id = {id}
    ON CONFLICT(snd_id) DO UPDATE SET status=excluded.status, place=excluded.place,
        base_place=excluded.base_place, topic=excluded.topic, at=excluded.at, confirmed=excluded.confirmed;
"""


def install_send_index(store):
    db = store.db
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='send_index'").fetchone():
        return
    with store.transaction():
        db.execute("""CREATE TABLE send_index(
            snd_id TEXT PRIMARY KEY, status TEXT, place TEXT, base_place TEXT, topic, at TEXT, confirmed INTEGER
        ) WITHOUT ROWID""")
        db.execute(_PROJECT)
        db.execute("CREATE INDEX ix_send_place_time ON send_index(status, place, julianday(at))")
        db.execute("CREATE INDEX ix_send_time ON send_index(status, julianday(at))")
        for operation in ("INSERT", "DELETE", "UPDATE"):
            images = {"INSERT": ("new",), "DELETE": ("old",), "UPDATE": ("old", "new")}[operation]
            body = ""
            if "old" in images:
                body += "DELETE FROM send_index WHERE snd_id = old.id;"
            if "new" in images:
                body += _REFRESH.format(id="new.id")
            db.execute(f"CREATE TRIGGER IF NOT EXISTS project_send_{operation} AFTER {operation} ON sends BEGIN {body} END")
            for image in images:
                key = f"{image}.key"
                prefixes = ("send_route", "outbound_topic", "send_time_a4", "send_time_e4")
                when = " OR ".join(f"{key} GLOB '{prefix}:*'" for prefix in prefixes)
                if operation == "UPDATE" and image == "old":
                    when = f"old.key IS NOT new.key AND ({when})"
                snd = f"substr({key}, instr({key}, ':') + 1)"
                db.execute(f"""CREATE TRIGGER IF NOT EXISTS project_meta_{operation}_{image} AFTER {operation} ON meta
                    WHEN {when} BEGIN {_REFRESH.format(id=snd)} END""")
                data = f"{image}.data"
                snd = f"json_extract({data},'$.refs.snd_id')"
                db.execute(f"""CREATE TRIGGER IF NOT EXISTS project_journal_{operation}_{image} AFTER {operation} ON journal
                    WHEN json_extract({data},'$.module') IN ('A4','E4') AND {snd} IS NOT NULL
                    BEGIN {_REFRESH.format(id=snd)} END""")
