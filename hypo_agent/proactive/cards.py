"""Build proactive news cards and forward a single assistant account message."""
from urllib.parse import urlencode

from pydantic import field_validator

from hypo_agent.gate.secrets import redact_secrets
from hypo_agent.schema import Delivery, Event, LinkCard, Model, new_id
from hypo_agent.tools import wechat_actions
from hypo_agent.tools.attachments import attachment_adapter
from hypo_agent.tools.contact_requests import adapter_call
from hypo_agent.tools.wechat_query import segment
from .state import core_db
from .x_radar import highlights_url_safe


class NewsCard(Model):
    url: str | None = None
    title: str | None = None
    description: str | None = None
    thumbnail_url: str | None = None
    source_evt_id: str | None = None

    @field_validator("url", "thumbnail_url")
    @classmethod
    def check_url(cls, value):
        if value is not None and (not highlights_url_safe(value) or redact_secrets(value) != value):
            raise ValueError("卡片地址必须是可分享的 HTTP(S) 链接")
        return value

    def link(self):
        if not self.url or not (self.title or "").strip():
            raise ValueError("链接卡片需要 url 和 title")
        return LinkCard(url=self.url, title=redact_secrets(self.title.strip()),
                        description=redact_secrets(self.description) if self.description else None,
                        thumbnail_url=self.thumbnail_url)


def content_parts(model, text, images, image_first, link):
    parts = [model(type="text", text=text)] if text or not link else []
    parts = [*images, *parts] if image_first else [*parts, *images]
    if link:
        parts.append(model(type="link", link=link))
    return parts


def check_original(event, channel_id):
    if (not event or event.kind != "message" or event.passive_system or not event.place
            or event.channel_id != channel_id or event.seen_from != "assistant"
            or not event.dedup_key.startswith(channel_id + ":")
            or event.dedup_key.startswith(channel_id + ":attachment-update:")):
        raise ValueError("请指定同一微信助手号收到的原始链接卡片")


def original_path(event):
    # Older incoming cards stored only the rendered title and URL.
    if "link" not in event.metadata:
        mid = segment(event.dedup_key.partition(":")[2])
        return f"/v1/wechat/messages/{mid}?" + urlencode({"conversationId": event.place.id})


def check_link(row):
    if row.get("kind") != "link" and row.get("appMessageType") not in (5, "5"):
        raise ValueError("原消息不是单篇微信链接卡片")


def forward_ok(data):
    return data.get("final") is True and data.get("state") in {"succeeded", "completed", "done"}


async def forward_core(ctx, channel, place, evt_id, note, request_id):
    channel_id = channel.id
    event = ctx.store.events.get(evt_id)
    check_original(event, channel_id)
    if path := original_path(event):
        check_link(await adapter_call(ctx, channel, "GET", path))
    node = ctx.nodes.director()
    target = f"{channel_id}:{place}"
    delivery = Delivery(id=new_id("dlv"), trace_id="system", node_id=node.id, events=[event],
                        expect="note", reply_place=target)
    result = await wechat_actions.run(ctx, node, delivery, "wechat.forward",
        {"channel_id": channel_id, "target": target, "evt_ids": [evt_id], "note": note or None}, request_id)
    return bool(result.data.get("dry_run")) or forward_ok(result.data)


def forward_body(core_path, channel, place, evt_id, note, request_id):
    if not core_path or channel.seen_from != "assistant":
        raise ValueError("转发需要助手号和原消息所在的 core.db")
    with core_db(core_path) as db:
        row = db.execute("SELECT data FROM events WHERE id=?", (evt_id,)).fetchone()
        event = Event.model_validate_json(row[0]) if row else None
        check_original(event, channel.id)
        if db.execute("SELECT 1 FROM events WHERE json_extract(data,'$.dedup_key')=? LIMIT 1",
                      (event.dedup_key + ":recall",)).fetchone():
            raise ValueError("原消息已撤回")
    return original_path(event), {
        "channel_id": channel.id, "target": place, "message_ids": [event.dedup_key.partition(":")[2]],
        "source_thread_id": event.place.id, "mode": "separate", "note": note or None,
        "idempotency_key": request_id,
    }


def dry_target(snapshot, channel, place):
    gate = getattr(snapshot, "gate", None)
    return gate and (gate.dry_run or channel in gate.dry_run_channels
                     or f"{channel}:{place}" in gate.dry_run_places)


def prepare_news(channel, text, metadata, *, ctx=None, snapshot=None):
    if not any(metadata.values()):
        return text, None, None
    card = NewsCard.model_validate(metadata)
    if not channel or attachment_adapter(channel, ctx, adapters=getattr(snapshot, "adapters", None)) != "wechat":
        if card.source_evt_id:
            raise ValueError("原卡片只能通过微信助手号转发")
        link = card.link()
        return text if link.url in text else f"{text or link.title}\n{link.url}", None, None
    if card.url:
        text = text.replace(card.url, "").strip()
    if card.source_evt_id:
        return text, None, card.source_evt_id
    return text, card.link(), None
