"""Hypo-WeChat /send-tasks 的本地请求契约，独立于适配器的出站模型。"""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pydantic.alias_generators import to_camel


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)


class Link(Request):
    title: str
    url: str
    description: str | None = None
    thumbnail_url: str | None = None


class Music(Request):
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
    subtype: int | None = None
    mv_maker_nickname: str | None = None
    mv_maker_username: str | None = None
    mv_nonce_id: str | None = None
    mv_object_id: str | None = None
    mv_operation_url: str | None = None


class ContactCard(Request):
    contact_id: str


class Pat(Request):
    user_id: str
    reference_message_id: str | None = None


class GroupNote(Request):
    text: str
    title: str | None = None
    format: str | None = None
    extra: str | None = None
    join_message_id: str | None = None


class MediaPath(Request):
    path: str


class BatchItem(MediaPath):
    kind: Literal["image", "video"]
    image_quality: Literal["standard", "original"] | None = None
    video_quality: Literal["normal", "original"] | None = None
    play_seconds: int | None = None
    thumbnail_path: str | None = None

    @model_validator(mode="after")
    def check_quality(self):
        if self.kind == "image" and (self.video_quality is not None or self.play_seconds is not None):
            raise ValueError("图片不接受视频参数")
        if self.kind == "video" and self.image_quality is not None:
            raise ValueError("视频不接受图片画质")
        return self


class MediaBatch(Request):
    as_set: bool = False
    items: list[BatchItem] = Field(min_length=2, max_length=99)


StickerId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class SavedSticker(Request):
    kind: Literal["saved"]
    sticker_id: StickerId


class PackSticker(Request):
    kind: Literal["pack"]
    sticker_id: StickerId
    pack_id: StickerId


class SendRequest(Request):
    target_id: str = Field(min_length=1)
    kind: str
    text: str | None = None
    mentions: dict | None = None
    quote: dict | None = None
    path: str | None = None
    filename: str | None = None
    media_type: str | None = None
    image_quality: Literal["standard", "original"] | None = None
    title: str | None = None
    url: str | None = None
    description: str | None = None
    media: MediaPath | None = None
    link: Link | None = None
    thumbnail_url: str | None = None
    music: Music | None = None
    contact_card: ContactCard | None = None
    pat: Pat | None = None
    group_note: GroupNote | None = None
    media_batch: MediaBatch | None = None
    video_quality: Literal["normal", "original"] | None = None
    play_seconds: int | None = None
    thumbnail_path: str | None = None
    duration_ms: int | None = None
    source: Annotated[SavedSticker | PackSticker, Field(discriminator="kind")] | None = None

    @model_validator(mode="after")
    def check_options(self):
        if self.media is not None and (self.path is not None or self.kind not in {"file", "image", "video", "voice"}):
            raise ValueError("media 与 path 只能选一个且仅用于媒体")
        for kind, fields in {
            "link": ("link", "thumbnail_url"), "music": ("music",), "contact_card": ("contact_card",),
            "pat": ("pat",), "group_note": ("group_note",), "media_batch": ("media_batch",),
            "video": ("video_quality", "play_seconds", "thumbnail_path"), "voice": ("duration_ms",),
            "image": ("image_quality",), "sticker": ("source",),
        }.items():
            if self.kind != kind and any(getattr(self, field) is not None for field in fields):
                raise ValueError(f"发送内容与 {kind} 不符")
        if self.kind == "sticker":
            if (self.path is None) == (self.source is None) or (self.path is not None and not self.path.strip()):
                raise ValueError("表情需要且只能指定 path 或 source")
            if any(v is not None for v in (self.text, self.mentions, self.quote, self.title, self.url, self.description)):
                raise ValueError("表情只接受表情来源和文件参数")
            if self.source is not None and (self.filename is not None or self.media_type is not None):
                raise ValueError("filename 和 mediaType 只用于本机文件")
        return self
