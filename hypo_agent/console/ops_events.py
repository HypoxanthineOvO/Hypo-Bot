"""Archive authenticated operations notifications without scheduling judgment."""
import hashlib

from hypo_agent.schema import (
    AgentError, Batch, Content, Event, OpsEventRequest, OpsEventResponse, Place, PlaceCard, Route, Sender, new_id,
)
from hypo_agent.switchboard.state import empty_tags
from hypo_agent.gate.notify import OPS_ALERT_PREFIX, OPS_CONSOLE_ALERT_PREFIX
from hypo_agent.shared.notices import coerce_notice, notice_from_card, render_wechat

WECHAT_OPS_KEY_PREFIXES = (
    "ops:wechat:",
    "ops:service:hypo-agent-wechat.service:",
    "ops:service:hypo-wechat-linux-reader.service:",
)


def _is_wechat_ops_alert_key(key: str) -> bool:
    return key.startswith(WECHAT_OPS_KEY_PREFIXES)


def owner_text(text: str, source_label: str | None = None, notice=None) -> str:
    """把系统通知整理成发给本人的短结构：发生了什么、关键要点、建议动作。"""
    notice = coerce_notice(notice) or notice_from_card(text, source_label)
    return render_wechat(notice)


owner_sentence = owner_text


async def ingest_ops_event(ctx, body: OpsEventRequest) -> OpsEventResponse:
    dedup_key = f"ops:{body.dedup_key}"
    prefix = OPS_CONSOLE_ALERT_PREFIX if _is_wechat_ops_alert_key(body.dedup_key) else OPS_ALERT_PREFIX
    snd_id = prefix + hashlib.sha256(dedup_key.encode()).hexdigest()[:26]
    route_reason = f"系统通知归档（{body.severity}）"
    with ctx.store.transaction():
        found = ctx.store.events.list(dedup_key=dedup_key, limit=1)
        duplicate = bool(found)
        if duplicate:
            event = found[0]
            batch = ctx.store.batches.require(event.bat_id)
            if (event.place is None or event.place.id != body.topic
                    or event.sender is None or event.sender.account != body.source
                    or not event.content or event.content[0].text != body.text
                    or (body.occurred_at is not None and body.occurred_at != event.occurred_at)
                    or batch.tags.route is None or batch.tags.route.reason != route_reason):
                raise AgentError("duplicate", "同一系统通知编号的内容不一致")
        else:
            at = ctx.now()
            event_occurred_at = body.occurred_at or at
            place_key = f"ops:{body.topic}"
            title = body.topic_title or body.topic
            if ctx.store.places.get(place_key) is None:
                ctx.store.places.put(PlaceCard(place_key=place_key, kind="direct", title=title))
            display_name = body.source_label
            if not display_name or display_name.strip() == body.source.strip():
                display_name = "系统通知"
            event = ctx.store.events.put(Event(
                id=new_id("evt"), bat_id=new_id("bat"), kind="message", dedup_key=dedup_key,
                occurred_at=event_occurred_at, received_at=at, channel_id="ops", seen_from="assistant", from_self=False,
                passive_system=True, disposition="accepted",
                place=Place(id=body.topic, kind="direct", title=title),
                sender=Sender(account=body.source, display_name=display_name),
                content=[Content(type="text", text=body.text)],
                payload={"notice": body.notice.model_dump(mode="json")} if body.notice else None,
            ))
            tags = empty_tags()
            tags.route = Route(action="record_only", reason=route_reason)
            batch = Batch(id=event.bat_id, place_key=place_key, event_ids=[event.id], opened_at=at,
                          closed_at=at, close_reason="single", tags=tags, status="done", stage="B4",
                          config_version=ctx.config.version)
            severity_label = {"info": "信息", "notice": "提醒", "alert": "告警"}[body.severity]
            ctx.store.batches.put(batch, ctx.entry(
                batch.id, "B4", "route", f"已归档{severity_label} · {title}", evt_id=event.id,
            ))

    alerted = False
    if body.severity == "alert":
        # 控制台/TG 留完整卡片；发到本人微信的是完整决策信息的精炼版。
        alert = await ctx.gate.submit(ctx.gate.owner_request(
            "important", owner_text(body.text, body.source_label, body.notice) or body.text,
            topic=body.topic, trace_id=batch.id, request_id=snd_id))
        alerted = alert.status == "sent"
    return OpsEventResponse(evt_id=event.id, bat_id=batch.id, duplicate=duplicate, alerted=alerted)
