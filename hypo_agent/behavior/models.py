"""Immutable snapshots and instructions exchanged with behavior plugins."""
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

HookName = Literal["on_message_received", "before_route_dispatch",
                   "before_context_render", "after_message_sent"]


class Value(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PluginSpec(Value):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    api_version: Literal[1] = 1
    version: str = "1"
    priority: int = 0
    hooks: tuple[HookName, ...]


class HookMeta(Value):
    invocation_id: str = ""
    trace_id: str
    conversation_key: str
    config_version: int
    at: AwareDatetime
    evt_id: str | None = None
    bat_id: str | None = None
    dlv_id: str | None = None
    snd_id: str | None = None


class MessageView(Value):
    meta: HookMeta
    event_id: str
    logical_message_id: str
    channel_id: str
    place_key: str
    place_kind: Literal["direct", "group"]
    requester_key: str | None = None
    is_owner: bool = False
    addressed: bool = False
    from_self: bool = False
    passive: bool = False
    backfill: bool = False
    occurred_at: AwareDatetime
    received_at: AwareDatetime
    visible_text: str = Field(default="", max_length=2048)
    media: tuple[str, ...] = ()


class RouteView(Value):
    meta: HookMeta
    messages: tuple[MessageView, ...]
    action: str
    route_reason: str
    reply_place: str
    eligible_optional_reply: bool = False
    chime_signal: bool = False
    # Accepted for compatibility with earlier hook payloads.
    chime_in_flight: bool = False
    unanswered_chime: bool = False
    emotion_eligible: bool = False
    formal: bool = False
    intent: str | None = None
    exempt_reasons: tuple[str, ...] = ()


class RouteVote(Value):
    kind: Literal["abstain", "suppress", "offer_reply"] = "abstain"
    reason_code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,63}$")
    reason: str | None = Field(default=None, max_length=160)

    @model_validator(mode="after")
    def reason_required(self):
        if self.kind != "abstain" and not (self.reason_code and self.reason):
            raise ValueError("a non-neutral vote requires a reason")
        return self


class Fragment(Value):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")
    kind: Literal["instruction", "state"] = "instruction"
    value: str | int | float | bool = Field(union_mode="left_to_right")


class RenderView(Value):
    meta: HookMeta
    node_kind: str
    expect: str
    reply_place: str | None = None
    requester_key: str | None = None
    exempt_reasons: tuple[str, ...] = ()
    route_reason_code: str | None = None
    formal: bool = False
    remaining_chars: int = 1800


class SentView(Value):
    meta: HookMeta
    receipt_key: str
    snd_id: str
    effective_route: str
    channel_message_id: str
    confirmed_at: AwareDatetime
    transport: Literal["adapter", "console", "comms"]
    send_role: Literal["reply", "chime_in", "ack", "notify"]
    parts: tuple[str, ...]
    confirmation_source: Literal["result", "query_result", "redelivery"]
    formal: bool = False
    exempt_reasons: tuple[str, ...] = ()
    lightweight: bool = False
