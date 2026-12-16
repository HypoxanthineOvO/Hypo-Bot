"""Durable conversation generations and conservative local greetings."""
from datetime import timedelta
import hashlib
import json
import re

STATE = "realtime:thread:"
TAKEN_OVER = "realtime:superseded:"
MERGED = "realtime:merged:"
EFFECT = "realtime:effect:"
REPLACED_REASON = "同一发言人补充了消息，已交给新一轮一起处理"

_GREETING = re.compile(r"(?:你好|您好|嗨|哈喽|哈啰|早|早呀|早啊|早安|早上好|"
                       r"中午好|下午好|晚上好|晚安|在吗|在么|在不在|谢谢|谢谢你|"
                       r"hello|hi|hey|good morning|good night|thanks|thank you)[？?！!。.…~～\s]*", re.I)
_CONTINUATION = re.compile(r"^(?:我(?:刚才|说的是|是说|的意思是|补充)|补充|纠正|更正|改[成为到]|"
                           r"改[周下明今]|等等|等一下|不对|说错|准确(?:地)?说|刚(?:才|刚)|"
                           r"actually\b|i mean\b|correction\b)", re.I)
READ_TOOLS = {"archive.search", "archive.read", "context.messages", "context.notices",
              "task.list", "capability.list", "issue.list", "issue.read"}


def read(ctx, key, default=None):
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def write(ctx, key, value):
    ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, json.dumps(value)))


def superseded(ctx, trace_id):
    return read(ctx, TAKEN_OVER + trace_id)


def reserve_effect(ctx, trace_id):
    """Call within the transaction that records the first effect's recovery intent."""
    if superseded(ctx, trace_id):
        return False
    if not read(ctx, EFFECT + trace_id):
        write(ctx, EFFECT + trace_id, True)
    return True


def sender_key(event):
    return (event.channel_id, event.sender.account) if event.sender and event.sender.account else None


def body(event):
    if not event.content or any(part.type != "text" or part.file_id for part in event.content):
        return ""
    return "\n".join(part.text or "" for part in event.content).strip()


def continuation(event):
    return bool(event.reply_to or _CONTINUATION.match(body(event)))


def eligible(ctx, event):
    if (event.kind != "message" or event.disposition != "accepted" or event.passive_system
            or not event.place or not sender_key(event)
            or (event.from_self and event.seen_from == "assistant")):
        return False
    cfg = ctx.config.current.routing.backfill
    if cfg.enabled and (event.received_at - event.occurred_at).total_seconds() > cfg.lag_s:
        return False
    if event.place.kind == "direct":
        return event.seen_from == "assistant" or event.addressed_to_assistant
    return event.seen_from == "assistant" and (event.addressed_to_assistant or continuation(event))


def merged_event_ids(ctx, batch):
    return list(dict.fromkeys([*read(ctx, MERGED + batch.id, ()), *batch.event_ids]))


def note_arrival(ctx, event, batch):
    if not eligible(ctx, event):
        return
    digest = hashlib.sha256(json.dumps((batch.place_key, sender_key(event))).encode()).hexdigest()
    key = STATE + digest
    current = read(ctx, key, {})
    old_id = current.get("batch")
    if not old_id:
        old_id = next((prior.bat_id for prior in reversed(ctx.store.messages_before(event, 12))
                       if sender_key(prior) == sender_key(event) and eligible(ctx, prior)), None)
    if old_id == batch.id:
        return
    generation = current.get("generation", 0) + 1
    write(ctx, key, {"batch": batch.id, "generation": generation})
    old = ctx.store.batches.get(old_id) if old_id else None
    if (not old or old.status not in ("closed", "waiting_judge", "routed")
            or read(ctx, EFFECT + old.id)
            or ctx.store.sends.list(trace_id=old.id, limit=1)
            or ctx.store.asks.list(trace_id=old.id, limit=1)
            or ctx.store.tasks.list(trace_id=old.id, limit=1)
            or ctx.store.cap_calls.list(trace_id=old.id, limit=1)):
        return
    events = [ctx.store.events.require(evt_id) for evt_id in merged_event_ids(ctx, old)]
    if any(sender_key(item) != sender_key(event) or not eligible(ctx, item) for item in events):
        return
    if event.place.kind == "group" and any(
            sender_key(ctx.store.events.require(evt_id)) != sender_key(event) for evt_id in batch.event_ids):
        return
    deliveries = ctx.store.deliveries.list(trace_id=old.id, limit=None)
    if any(delivery.status not in ("queued", "submitted") or delivery.expect != "reply"
           for delivery in deliveries):
        return
    if not current and any(legacy_effect(ctx, delivery) for delivery in deliveries):
        return
    write(ctx, MERGED + batch.id, [item.id for item in events])
    write(ctx, TAKEN_OVER + old.id, {"batch": batch.id, "generation": generation})
    old.status, old.stage = "done", "B4"
    ctx.store.batches.put(old, ctx.entry(old.id, "B4", "route", REPLACED_REASON, outcome="skipped",
        config_version=old.config_version, detail={"reason_code": "superseded", "replacement_batch": batch.id}))
    return old.id


def legacy_effect(ctx, delivery):
    rows = ctx.store.db.execute("SELECT value FROM meta WHERE key GLOB ?", (f"tool_intent:{delivery.id}:*",))
    for (value,) in rows:
        try:
            record = json.loads(value)
        except ValueError:
            return True
        if not isinstance(record, dict) or record.get("tool") not in READ_TOOLS:
            return True
    return False


def pending_ask(ctx, place, owner=False):
    for ask in ctx.store.asks.list(status="open", limit=None):
        if owner or ask.context.where == place:
            return True
        source = ctx.store.batches.get(ask.trace_id)
        if source and source.place_key == place:
            return True
    return False


def greeting(event):
    """Only a complete, text-only salutation from a private assistant conversation."""
    if (not event.place or event.place.kind != "direct" or event.seen_from != "assistant"
            or event.passive_system or event.from_self or event.reply_to or event.mentions_owner):
        return None
    text = body(event)
    if not _GREETING.fullmatch(text):
        return None
    key = text.rstrip("？?！!。.…~～ \t\n").casefold()
    if key in ("在吗", "在么", "在不在"):
        return "在呢，怎么啦？"
    if key in ("谢谢", "谢谢你"):
        return "不客气～"
    if key in ("thanks", "thank you"):
        return "You're welcome!"
    if key in ("hi", "hey", "hello", "good morning", "good night"):
        return {"good morning": "Morning!", "good night": "Good night!"}.get(key, "Hi!")
    if key in ("早", "早呀", "早啊", "早安", "早上好"):
        return "早呀！"
    if key in ("中午好", "下午好", "晚上好", "晚安"):
        return key + "～"
    return "你好呀！"


def prior_reply(ctx, batch, event, *, visible):
    if not eligible(ctx, event) or greeting(event):
        return None
    follow_up = continuation(event)
    since = event.received_at - timedelta(seconds=60)
    rows = ([ctx.store.resolve_reply_target(event)] if event.reply_to else
            reversed(ctx.store.place_timeline_before(batch.place_key, before_at=event.received_at,
                                                    after_at=since, limit=25)))
    for row in rows:
        if (not row or not row.send or row.place_key != batch.place_key
                or not since <= row.at <= event.received_at):
            continue
        send = row.send
        if (send.status != "sent" or send.kind != "say" or not send.dlv_id or send.origin_snd_id
                or not row.text.strip() or send.id.startswith("snd_ack_") or not visible(row)):
            continue
        old = ctx.store.deliveries.get(send.dlv_id)
        if (not old or old.expect != "reply" or old.reply_place != batch.place_key
                or not any(item.kind == "message" and sender_key(item) == sender_key(event)
                           for item in old.events[-1:])):
            continue
        opener = body(old.events[-1]).rstrip("？?！!。.…~～ ").casefold() in ("在吗", "在么", "在不在")
        if not (follow_up or (opener and (old.facts or {}).get("lightweight_reply"))):
            return None
        relation = "explicit_reply" if event.reply_to else "same_speaker_follow_up" if follow_up else "greeting_follow_up"
        return {"snd_id": send.id, "dlv_id": old.id, "evt_id": event.id, "text": row.text[:1200],
                "relation": relation}
    return None
