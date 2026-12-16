from typing import Literal
from pydantic import Field, model_validator
from .base import Model, Level, Time, Error
from .events import Event, Tags
from .cards import NodeCard

NO_REPLY_ANOMALY = "no_reply_anomaly"
OWNER_ALREADY_REPLIED = "owner_already_replied"
FOLLOWUP_SEND_PREFIX = "snd_followup_"


class DeliveryPerson(Model):
    person_id: str
    name: str
    level: Level


class ContextMessage(Model):
    at: Time | None = Field(default=None, exclude_if=lambda value: value is None)
    role: Literal["owner", "assistant", "other"]
    speaker: str
    text: str
    place_key: str | None = Field(default=None, exclude_if=lambda value: value is None)
    evt_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    snd_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    from_node: str | None = Field(default=None, exclude_if=lambda value: value is None)
    from_node_name: str | None = Field(default=None, exclude_if=lambda value: value is None)
    topic: str | None = Field(default=None, exclude_if=lambda value: value is None)
    source_refs: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    ask_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    ask_code: int | None = Field(default=None, exclude_if=lambda value: value is None)
    origin_place_key: str | None = Field(default=None, exclude_if=lambda value: value is None)
    followup: str | None = Field(default=None, exclude_if=lambda value: value is None)
    redacted: bool = Field(default=False, exclude_if=lambda value: not value)


class OpenAskSummary(Model):
    ask_id: str
    code: int
    from_node: str
    from_node_name: str = ""
    question: str
    options: list[str] = Field(default_factory=list)
    urgency: str = "now"


class DeliveryContext(Model):
    mode: Literal["delta", "window"] = "window"
    recent_messages: list[ContextMessage] = Field(default_factory=list, exclude_if=lambda value: not value)
    omitted_count: int = Field(default=0, exclude_if=lambda value: not value)
    omitted_summary: str | None = Field(default=None, exclude_if=lambda value: value is None)
    replied_message: ContextMessage | None = Field(default=None, exclude_if=lambda value: value is None)
    later_messages: list[ContextMessage] = Field(default_factory=list, exclude_if=lambda value: not value)
    origin_messages: list[ContextMessage] = Field(default_factory=list, exclude_if=lambda value: not value)
    other_owner_notices: list[ContextMessage] = Field(default_factory=list, exclude_if=lambda value: not value)
    open_asks: list[OpenAskSummary] = Field(default_factory=list, exclude_if=lambda value: not value)
    place_facts: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)

    def is_empty(self) -> bool:
        return not (
            self.recent_messages
            or self.omitted_count
            or self.omitted_summary
            or self.replied_message
            or self.later_messages
            or self.origin_messages
            or self.other_owner_notices
            or self.open_asks
            or self.place_facts
        )


class Delivery(Model):
    id: str
    trace_id: str
    node_id: str
    events: list[Event]
    tags: Tags | None = None
    person: DeliveryPerson | None = None
    expect: Literal["reply", "relay", "task", "note"]
    reply_place: str | None = None
    facts: dict | None = None
    origin_snd_id: str | None = None
    origin_dlv_id: str | None = None
    status: Literal["queued", "submitted", "finished", "failed", "cancelled"] = "queued"
    attempts: int = 0
    submitted_at: Time | None = None
    finished_at: Time | None = None
    last_error: Error | None = None
    context: DeliveryContext | None = Field(default=None, exclude_if=lambda value: value is None or value.is_empty())

    @property
    def optional_chime_in(self) -> bool:
        return bool(self.tags and self.tags.route.reason_code == "group_chime_in")


class SessionEvent(Model):
    session_ref: str
    seq: int = Field(ge=1)
    type: Literal["text", "tool_call", "turn_end", "error"]
    dlv_id: str | None = None
    data: dict = Field(default_factory=dict)


class Bootstrap(Model):
    node: NodeCard
    guides: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    instructions: str = ""


class JudgeScore(Model):
    option: str
    p: float = Field(ge=0, le=1, allow_inf_nan=False)


class JudgeResult(Model):
    choice: str
    confidence: float = Field(ge=0, le=1)
    model: str
    latency_ms: float = 0
    scores: list[JudgeScore] = Field(default_factory=list)
    provider_confidence: float | None = Field(default=None, ge=0, le=1)
    input_tokens: int | None = Field(default=None, ge=0)
    cached_tokens: int | None = Field(default=None, ge=0)
    request_id: str | None = None

    @model_validator(mode="after")
    def distribution(self):
        if self.scores:
            options = [score.option for score in self.scores]
            if len(options) != len(set(options)) or self.choice not in options:
                raise ValueError("概率分布选项须唯一且包含选中项")
            if abs(sum(score.p for score in self.scores) - 1) > 1e-6:
                raise ValueError("全部选项的概率之和必须为 1")
        return self
