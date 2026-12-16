"""JSON values in the agent metadata table."""
import json


def load(ctx, key, default=None):
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def save(ctx, key, value):
    ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, json.dumps(value)))
