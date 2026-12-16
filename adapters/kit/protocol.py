"""适配器共用的能力和健康响应。"""
from hypo_agent.schema import AdapterCapabilities, Health, OutboxMessage, RawEvent


def capabilities(channel, *, supports_topics=False, reports_members=False):
    read_only = channel.seen_from == "owner"
    return AdapterCapabilities(can_send=not read_only, can_send_file=not read_only,
                               read_only=read_only, supports_topics=supports_topics,
                               reports_members=reports_members)


def health(store, channel_id):
    received = store.db.execute(
        "SELECT event FROM pending WHERE channel=? ORDER BY rowid DESC LIMIT 1",
        (channel_id,)).fetchone()
    sent = store.db.execute(
        "SELECT message FROM sent WHERE channel=? ORDER BY rowid DESC LIMIT 1",
        (channel_id,)).fetchone()
    return Health(ok=True,
        last_received_at=RawEvent.model_validate_json(received[0]).occurred_at if received else None,
        last_sent_at=OutboxMessage.model_validate_json(sent[0]).at if sent else None)
