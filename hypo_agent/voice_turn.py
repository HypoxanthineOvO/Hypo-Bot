"""Server-owned markers for text turns submitted through the Voice API."""

from datetime import datetime

VOICE_PLACE_PREFIX = "voice:"
VOICE_PLACE_KEY_PREFIX = "console:" + VOICE_PLACE_PREFIX
VOICE_DEDUP_PREFIX = "console:voice:"
VOICE_INSTRUCTION = (
    '这是设备语音对话。用 outbox.send(kind="say") 在本轮原会话回复一到两句适合朗读的简短中文。'
    '只用纯文本，不写 Markdown、链接或表情。需要较长的后台工作时，先简短说明进度。'
    '控制智能家居用 home.* 工具，不要调用 home.speaker.say 复述回复，语音桥会播报。'
)


def is_voice_turn(event):
    return (event.channel_id == "console" and event.kind == "message"
            and (event.payload or {}).get("type") == "voice_turn")


def save_batch_result(ctx, batch, entry=None):
    if not (batch.place_key.startswith(VOICE_PLACE_KEY_PREFIX) and batch.status in ("done", "failed")):
        return ctx.store.batches.put(batch, entry)
    # Keep the first terminal timestamp with the batch update, even if the
    # journal is later archived or a caller writes the same terminal state again.
    with ctx.store.transaction():
        at = entry.at if entry is not None else ctx.now()
        ctx.store.db.execute("INSERT OR IGNORE INTO meta VALUES(?,?)",
                            (f"voice_terminal_at:{batch.id}", at.isoformat()))
        return ctx.store.batches.put(batch, entry)


def terminal_at(ctx, batch):
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
                              (f"voice_terminal_at:{batch.id}",)).fetchone()
    return datetime.fromisoformat(row[0]) if row else batch.closed_at or batch.opened_at
