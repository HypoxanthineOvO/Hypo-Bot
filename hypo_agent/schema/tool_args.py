from typing import Literal
from pydantic import Field, StrictBool, model_validator
from .base import WeChatReply, WeChatMentions, Model, Time, Label, SendContent
from .sending import Target, AskContext
from .work import Executor, AskChange
from .cards import NodeCard, Person, PlaceCard


class ArchiveSearchArgs(Model):
    query: str
    kinds: list[str] = Field(default_factory=list)
    limit: int = Field(default=20, ge=1, le=100)
    all_words: bool | None = None
    object_id: str | None = Field(default=None, min_length=1)
    person_id: str | None = Field(default=None, min_length=1)
    place_key: str | None = Field(default=None, min_length=1)
    include_stale: bool = Field(default=False, description="同时搜索陈旧、过期或已被替代的历史记录。")


class ArchiveReadArgs(Model):
    id: str


class ContextMessagesArgs(Model):
    place_key: str | None = None
    query: str = ""
    evt_ids: list[str] = Field(default_factory=list)
    since: Time | None = None
    before: Time | None = None
    limit: int = Field(default=15, ge=1, le=50)


class ContextNoticesArgs(Model):
    query: str = ""
    from_node: str | None = None
    topic: str | None = None
    include_asks: bool = True
    since: Time | None = None
    limit: int = Field(default=15, ge=1, le=50)


class ArchiveWriteArgs(Model):
    kind: Literal["quote", "object", "guide", "deadline", "correction"]
    data: dict
    source_refs: list[str] = Field(min_length=1)
    scopes: list[str] | None = Field(default=None, exclude_if=lambda value: value is None,
        description='仅用于 guide。可填 global、node:<节点>、place:<会话>、tag:<标签>、person:<人物>。')


class CapabilityListArgs(Model):
    query: str = ""


class CapabilityCallArgs(Model):
    capability_id: str
    args: dict = Field(default_factory=dict)


class OutboxSendArgs(Model):
    as_group: bool = Field(False, exclude_if=lambda v: not v, description="微信连续 2–99 张图片或视频成组发送")
    kind: Literal["say", "file", "notify_owner"] = "say"
    target: Target
    content: list[SendContent]
    reply_to: WeChatReply | None = Field(default=None, exclude_if=lambda value: value is None,
        description="同一微信会话内的可见 evt_id、微信消息 id 或含 messageId/serverId 的原消息引用")
    mentions: WeChatMentions | None = Field(default=None, exclude_if=lambda value: value is None,
        description="微信群成员 ID 列表或含 userIds、all、positions 的对象")
    deferrable: bool = False
    extra_labels: list[Label] = Field(default_factory=list)
    source_refs: list[str] = Field(default_factory=list)
    origin_snd_id: str | None = None
    confirm_cross_place: StrictBool = Field(default=False, description="已确认要从当前群发送到另一个群")

    @model_validator(mode="after")
    def sticker_sources(self):
        if any(part.reply_to or part.mentions for part in self.content):
            raise ValueError("reply_to 和 mentions 请放在发送参数顶层")
        if any(part.type == "sticker" and part.file_id is not None for part in self.content):
            raise ValueError("表情请使用 sticker_id、local_path 或 source，file_id 由核心登记")
        return self


class AskOwnerArgs(Model):
    question: str
    context: AskContext
    options: list[str]
    urgency: Literal["now", "nightly"] = "now"
    default_option: str | None = None
    change: AskChange | None = None


class TaskOpenArgs(Model):
    title: str
    brief: str
    executor: Executor | None = None
    due: Time | None = None
    repeat_every_s: int | None = Field(default=None, ge=60, le=30 * 86400)
    repeat_until: Time | None = None


class TaskUpdateArgs(Model):
    tsk_id: str
    status: Literal["running", "waiting_owner", "waiting_other", "done", "failed", "timed_out"]
    last_note: str = ""
    outputs: list[str] = Field(default_factory=list)
    due: Time | None = None
    repeat_every_s: int | None = Field(default=None, ge=60, le=30 * 86400)
    repeat_until: Time | None = None
    clear_due: bool = False
    clear_repeat: bool = False

    @model_validator(mode="after")
    def check_schedule(self):
        if self.clear_due and self.due is not None:
            raise ValueError("clear_due 与 due 不能同时设置")
        if self.clear_repeat and (self.repeat_every_s is not None or self.repeat_until is not None):
            raise ValueError("clear_repeat 与周期参数不能同时设置")
        return self


class TaskCloseArgs(Model):
    tsk_id: str
    result: Literal["done", "failed"] = "done"
    last_note: str = ""
    outputs: list[str] = Field(default_factory=list)
