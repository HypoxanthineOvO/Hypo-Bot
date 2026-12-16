"""信箱明细只记来源和接收结果，不复制渠道账号。"""
from hypo_agent.schema import DetailEntity


def accept_detail(ctx, event, *, duplicate=False):
    channel = next((item for item in ctx.config.current.channels.channels
                    if item.id == event.channel_id), None)
    source = None
    if event.channel_id:
        source = DetailEntity(id=event.channel_id, name=channel.title if channel else
                              "控制台" if event.channel_id == "console" else "").model_dump()
    place = DetailEntity(id=f"{event.channel_id}:{event.place.id}", name=event.place.title).model_dump() if event.place else None
    payload = event.payload or {}
    ignored = event.disposition == "ignored"
    return {"kind": "accept", "channel_kind": channel.kind if channel else None,
        "channel": source, "place": place, "event_kind": event.kind,
        "content_count": len(event.content), "duplicate": duplicate, "ignored": ignored,
        "ignore_reason": "助手账号自己发出的消息" if ignored else None,
        "previous_level": payload.get("previous_level") if event.kind == "member_joined" else None,
        "new_level": 0 if event.kind == "member_joined" else None}


DUPLICATE_SQL = """SELECT 1 FROM journal
            WHERE json_extract(data,'$.trace_id') = ? AND json_extract(data,'$.evt_id') = ?
              AND +json_extract(data,'$.module') = 'A3' AND json_extract(data,'$.action') = 'accept'
              AND json_extract(data,'$.detail.duplicate') = 1 LIMIT 1"""


def record_duplicate(ctx, event):
    # Keep the trace index eligible and preserve only the first replay confirmation.
    if ctx.store.db.execute(DUPLICATE_SQL, (event.bat_id, event.id)).fetchone():
        return
    ctx.log(event.bat_id, "A3", "accept", "重复事件已确认", evt_id=event.id,
            detail=accept_detail(ctx, event, duplicate=True), outcome="skipped")
