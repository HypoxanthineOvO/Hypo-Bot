from typing import Literal
from pydantic import Field, model_serializer
from .base import ReplyRef, Mentions, Model, Time, Place, Sender
from .adapter_content import AdapterContent
from .events import RawEvent
from .raw_content import RawContent


class EventsRequest(Model):
    events: list[RawEvent]


class EventsResponse(Model):
    accepted: list[str]


class AdapterSend(Model):
    as_group: bool = Field(False, exclude_if=lambda v: not v, description="连续 2–99 张图片或视频成组发送")
    snd_id: str
    place_id: str
    content: list[AdapterContent]
    reply_to: ReplyRef | None = Field(default=None, exclude_if=lambda value: value is None,
        description="同一会话内的可见 evt_id、渠道消息 id 或含 messageId/serverId 的原消息引用")
    mentions: Mentions | None = Field(default=None, exclude_if=lambda value: value is None,
        description="群成员 ID 列表或含 userIds、all、positions 的对象")
    topic: str | None = None
    disable_notification: bool | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        data = handler(self)
        if self.disable_notification is None:
            data.pop("disable_notification", None)
        return data


class TelegramNotifyRequest(Model):
    snd_id: str = Field(min_length=1)
    place_id: str | None = None
    topic: str | None = None
    text: str = Field(min_length=1)
    silent: bool = False
    parse_mode: Literal["HTML", None] = "HTML"
    edit_message_id: str | None = None
    replace_message_id: str | None = None
    reply_markup: dict | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        data = handler(self)
        for key in ("edit_message_id", "replace_message_id", "reply_markup"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class AdapterSent(Model):
    channel_message_id: str


class SendStatus(Model):
    state: Literal["sent", "not_seen"]
    channel_message_id: str | None = None


class AdapterCapabilities(Model):
    can_send: bool = True
    can_send_file: bool = True
    can_send_voice: bool = False
    can_send_sticker: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    read_only: bool = False
    max_text_len: int = 10000
    supports_topics: bool = False
    reports_members: bool = False
    render_markdown_plain: bool = False
    adapter_kind: str | None = Field(default=None, exclude_if=lambda value: value is None)
    supports_refetch: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    supports_typing: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    supports_contact_requests: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    extensions: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)


class Health(Model):
    ok: bool
    last_received_at: Time | None = None
    last_sent_at: Time | None = None


class TranscribeRequest(Model):
    path: str


class TranscribeResponse(Model):
    text: str


class SimulateRequest(Model):
    place: Place
    sender: Sender
    text: str = ""
    mentions_assistant: bool = False
    mentions_owner: bool = False
    mentions_owner_explicit: bool | None = None
    reply_to: str | None = None
    content: list[RawContent] | None = None
    occurred_at: Time | None = None
    passive_system: bool = False
    from_self: bool | None = None
    dedup_key: str | None = None


class PresetsResponse(Model):
    places: list[Place]
    senders: list[Sender]


class OutboxMessage(AdapterSend):
    channel_message_id: str
    at: Time


class OutboxResponse(Model):
    messages: list[OutboxMessage] = Field(default_factory=list)
