from typing import Literal
from pydantic import Field, model_validator
from .base import Model, Time, Error, Label, SendContent


class PlaceTarget(Model):
    place: str


class PersonTarget(Model):
    person_id: str


class OwnerTarget(Model):
    owner_tier: Literal["important", "nightly", "info"]
    topic: str | None = None


Target = PlaceTarget | PersonTarget | OwnerTarget


class GateVerdict(Model):
    decision: Literal["allow", "block", "ask_owner", "defer"]
    reason: str
    failed_labels: list[Label] = Field(default_factory=list)
    ask_id: str | None = None
    decided_by: Literal["rules", "owner"] = "rules"


class SendRequest(Model):
    as_group: bool = Field(False, exclude_if=lambda v: not v, description="微信连续 2–99 张图片或视频成组发送")
    id: str
    trace_id: str
    dlv_id: str | None = None
    from_node: str
    kind: Literal["say", "file", "notify_owner"]
    target: Target
    content: list[SendContent]
    deferrable: bool = False
    extra_labels: list[Label] = Field(default_factory=list)
    labels: list[Label] = Field(default_factory=list)
    source_refs: list[str] = Field(default_factory=list)
    origin_snd_id: str | None = None
    content_hash: str
    status: Literal["received", "relayed", "blocked", "waiting_ask", "deferred",
                    "approved", "sending", "sent", "failed", "unknown", "dry_run"] = "received"
    verdict: GateVerdict | None = None
    attempts: int = 0
    channel_message_id: str | None = None
    last_error: Error | None = None

    @model_validator(mode="after")
    def valid_content(self):
        if any(c.local_path is not None for c in self.content):
            raise ValueError("发送申请中的本机文件须先登记为 file_id")
        if self.from_node != "core" and not self.dlv_id:
            raise ValueError("会话发起的申请必须带 dlv_id")
        return self


class AskContext(Model):
    who: str
    where: str
    quote: str
    guess: str


class Answer(Model):
    choice: str
    note: str | None = None
    via: Literal["chat", "console"]
