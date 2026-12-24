from datetime import datetime
from typing import Annotated, Literal
from hypo_agent.timezones import get_timezone
from pathlib import Path
from pydantic import BaseModel, ConfigDict, Field, AfterValidator, StringConstraints, model_serializer, model_validator
from pydantic.json_schema import SkipJsonSchema
from ulid import ULID


def aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("时间必须带时区")
    return value


Time = Annotated[datetime, AfterValidator(aware)]
Level = Annotated[int, Field(ge=0, le=4)]
Confidence = Annotated[float, Field(ge=0, le=1)]
PREFIXES = {"evt", "bat", "jr", "dlv", "snd", "ask", "tsk", "cap",
            "nd", "ps", "obj", "qt", "fil"}


def new_id(prefix: str) -> str:
    if prefix not in PREFIXES:
        raise ValueError(f"未知标识前缀：{prefix}")
    return f"{prefix}_{ULID()}"


def now(timezone: str | None = None) -> datetime:
    return datetime.now(get_timezone(timezone))


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


ErrorCode = Literal["invalid_request", "unauthorized", "forbidden", "not_found",
                    "duplicate", "unavailable", "timeout", "rate_limited", "internal"]
HTTP_STATUS = dict(invalid_request=400, unauthorized=401, forbidden=403,
                   not_found=404, duplicate=409, rate_limited=429, internal=500,
                   unavailable=503, timeout=504)


class Error(Model):
    code: ErrorCode
    message: str
    retryable: bool = False
    retry_after_s: float | None = None


class AgentError(Exception):
    def __init__(self, code: ErrorCode, message: str, retryable: bool = False):
        self.error = Error(code=code, message=message, retryable=retryable)
        super().__init__(message)


READONLY_PRIVATE = "readonly_private"


class Label(Model):
    info_class: str
    node_id: str | None = None


class Content(Model):
    type: Literal["text", "voice", "image", "file"]
    text: str | None = None
    file_id: str | None = None


StickerId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80,
                                              pattern=r"^[a-zA-Z0-9_.-]+$")]
RemoteStickerId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
WeChatStickerId = RemoteStickerId


class SavedStickerSource(Model):
    kind: Literal["saved"]
    stickerId: RemoteStickerId


class PackStickerSource(Model):
    kind: Literal["pack"]
    packId: RemoteStickerId
    stickerId: RemoteStickerId


StickerSource = Annotated[SavedStickerSource | PackStickerSource, Field(discriminator="kind")]


PeerId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)]
WeChatId = PeerId


class MentionOptions(Model):
    model_config = ConfigDict(populate_by_name=True)
    user_ids: list[PeerId] | None = Field(None, alias="userIds")
    all: bool | None = None
    positions: list | None = None


Mentions = Annotated[list[PeerId], Field(min_length=1)] | MentionOptions
WeChatMentions = Mentions


class LinkCard(Model):
    title: str
    url: str
    description: str | None = None
    thumbnail_url: str | None = None


class MusicCard(Model):
    model_config = ConfigDict(extra="allow")
    title: str
    url: str
    singer: str | None = None
    album: str | None = None
    cover_url: str | None = None
    data_url: str | None = None
    low_url: str | None = None
    low_data_url: str | None = None
    lyric: str | None = None
    app_id: str | None = None
    duration: int | None = None
    mid: str | None = None


class ContactCard(Model):
    contact_id: PeerId


class Pat(Model):
    user_id: PeerId
    reference_message_id: str | None = None


class GroupNote(Model):
    text: str
    title: str | None = None
    format: str | None = None
    extra: str | None = None
    join_message_id: str | None = None


CARD_TYPES = ("link", "music", "contact_card", "pat", "group_note")


class SendOptions(Model):
    type: Literal["text", "file", "sticker", "link", "music", "contact_card", "pat", "group_note"]
    link: LinkCard | None = Field(None, exclude_if=lambda v: v is None)
    music: MusicCard | None = Field(None, exclude_if=lambda v: v is None)
    contact_card: ContactCard | None = Field(None, exclude_if=lambda v: v is None)
    pat: Pat | None = Field(None, exclude_if=lambda v: v is None)
    group_note: GroupNote | None = Field(None, exclude_if=lambda v: v is None)
    as_voice: bool = Field(False, exclude_if=lambda v: not v, description="音频默认按文件发送，设为 true 按原生语音发送")
    as_group: bool = Field(False, exclude_if=lambda v: not v, description="连续 2–99 个图片或视频成组发送")
    video_quality: Literal["normal", "original"] | None = Field(None, exclude_if=lambda v: v is None)
    thumbnail_path: str | None = Field(None, exclude_if=lambda v: v is None, description="视频封面的本机文件路径")
    play_seconds: int | None = Field(None, exclude_if=lambda v: v is None)
    duration_ms: int | None = Field(None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def matching_card(self):
        for key in CARD_TYPES:
            if (getattr(self, key) is not None) != (self.type == key):
                raise ValueError(f"{key} 类型需要同名内容对象")
        return self


class MessageRef(Model):
    messageId: PeerId | None = Field(default=None, exclude_if=lambda value: value is None)
    serverId: PeerId | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def require_id(self):
        if not self.messageId and not self.serverId:
            raise ValueError("引用缺少原消息编号")
        return self


WeChatMessageRef = MessageRef
ReplyRef = PeerId | MessageRef
WeChatReply = ReplyRef


class SendContent(SendOptions, Content):
    # 工具只接受顶层参数。内部随首个文字段保存，让延迟发送与重放也能恢复原引用。
    reply_to: SkipJsonSchema[ReplyRef | None] = Field(default=None, exclude_if=lambda value: value is None)
    mentions: SkipJsonSchema[Mentions | None] = Field(default=None, exclude_if=lambda value: value is None)
    local_path: str | None = Field(default=None, min_length=1,
        description="本机文件路径，用于 file 或 sticker，核心会自动登记附件。表情须使用绝对路径。")
    as_file: bool = Field(default=False, exclude_if=lambda value: not value,
        description="图片和视频默认原生发送，设为 true 按普通文件发送。")
    image_quality: Literal["original", "standard"] | None = Field(default=None, exclude_if=lambda value: value is None,
        description="图片默认发送原图，as_file=true 时忽略。")
    sticker_id: StickerId | None = Field(default=None, exclude_if=lambda value: value is None)
    source: StickerSource | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def check_file_source(self):
        if self.type != "file" and (self.as_file or self.image_quality is not None):
            raise ValueError("只有文件内容才能提供 as_file 或 image_quality")
        if self.type == "sticker":
            if (self.text is not None or sum(value is not None for value in
                    (self.file_id, self.local_path, self.sticker_id, self.source)) != 1):
                raise ValueError("表情内容须且只能指定一种来源")
            if self.local_path is not None and not Path(self.local_path).is_absolute():
                raise ValueError("表情文件须使用绝对路径")
            return self
        if self.sticker_id is not None or self.source is not None:
            raise ValueError("只有表情内容才能提供 sticker_id 或 source")
        if self.type == "file" and (self.file_id is None) == (self.local_path is None):
            raise ValueError("文件内容必须提供 file_id 或 local_path，二选一")
        if self.type != "file" and self.local_path is not None:
            raise ValueError("只有文件内容才能提供 local_path")
        return self

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        data = handler(self)
        if self.local_path is None:
            data.pop("local_path", None)
        return data


class Place(Model):
    id: str
    kind: Literal["direct", "group"]
    title: str


class Sender(Model):
    account: str
    display_name: str
