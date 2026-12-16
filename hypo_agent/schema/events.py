from typing import Literal
from pydantic import Field, model_serializer
from .base import Model, Time, Level, Confidence, Error, Place, Sender, Content
from .raw_content import RawContent


class Transcript(Model):
    status: Literal["pending", "ok", "failed"]
    text: str | None = None


class Enrich(Model):
    transcript: Transcript | None = None
    mentions_assistant: bool = Field(default=False, exclude_if=lambda value: not value)


class RawEvent(Model):
    kind: Literal["message", "member_joined"] = "message"
    mentions_owner: bool = False
    mentions_owner_explicit: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    dedup_key: str
    occurred_at: Time
    seen_from: Literal["owner", "assistant"]
    from_self: bool
    place: Place
    sender: Sender
    content: list[RawContent]
    mentions_assistant: bool = False
    reply_to: str | None = None
    passive_system: bool = False
    metadata: dict = Field(default_factory=dict, exclude_if=lambda v: not v)

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        data = handler(self)
        # 保持普通旧消息的 wire/指纹不变，也兼容旧信箱显式传 kind="message"。
        if self.kind == "message":
            data.pop("kind", None)
        if not self.mentions_owner:
            data.pop("mentions_owner", None)
        if not self.passive_system:
            data.pop("passive_system", None)
        return data


class Event(Model):
    id: str
    kind: Literal["message", "member_joined", "timer", "task_report", "system"]
    dedup_key: str
    occurred_at: Time
    received_at: Time
    channel_id: str | None = None
    seen_from: Literal["owner", "assistant"] | None = None
    from_self: bool | None = None
    place: Place | None = None
    sender: Sender | None = None
    content: list[Content] = Field(default_factory=list)
    mentions_owner: bool = False
    mentions_owner_explicit: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    mentions_assistant: bool = False
    reply_to: str | None = None
    passive_system: bool = False
    metadata: dict = Field(default_factory=dict, exclude_if=lambda v: not v)
    payload: dict | None = None
    bat_id: str
    enrich: Enrich = Field(default_factory=Enrich)
    disposition: Literal["accepted", "ignored"] = "accepted"

    @property
    def addressed_to_assistant(self):
        return self.mentions_assistant or self.enrich.mentions_assistant


class PersonTag(Model):
    person_id: str | None = None
    known: bool
    level: Level


class Matter(Model):
    category: str
    about_owner: Confidence
    needs_action: Confidence
    urgent: Confidence


class OwnerNode(Model):
    node_id: str
    confidence: Confidence
    by: Literal["binding", "judge"]


class Route(Model):
    action: Literal["direct", "director", "record_only", "hold"]
    node_id: str | None = None
    reason: str
    reason_code: str | None = Field(default=None, exclude_if=lambda value: value is None)


ActionId = Literal["notify_now", "follow_up", "update_records", "record_todo", "record_idea", "save", "delegate", "just_read"]


class ActionScore(Model):
    probability: Confidence
    threshold: Confidence
    met: bool
    suggested: bool


class Tags(Model):
    person: PersonTag
    from_owner: bool
    to_assistant: bool
    matter: Matter
    owner_node: list[OwnerNode]
    route: Route
    actions: dict[ActionId, ActionScore] = Field(default_factory=dict)
    mention_intent: str | None = Field(default=None, exclude_if=lambda value: value is None)
    chime_in: str | None = Field(default=None, exclude_if=lambda value: value is None)
