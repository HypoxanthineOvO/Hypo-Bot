"""核心展开附件后的适配器 wire 内容，不改变内部 SendContent。"""
from typing import Literal
from pathlib import Path
from pydantic import Field, field_validator, model_serializer, model_validator
from .base import SendOptions, SendContent, StickerId, StickerSource
from .raw_content import RawContent


class AdapterContent(SendOptions):
    text: str | None = None
    file_id: str | None = None
    path: str | None = None
    name: str | None = None
    mime: str | None = None
    as_file: bool = Field(default=False, exclude_if=lambda value: not value)
    image_quality: Literal["original", "standard"] | None = Field(default=None, exclude_if=lambda value: value is None)
    size: int | None = Field(default=None, ge=0)
    local_path: str | None = Field(default=None, min_length=1)
    sticker_id: StickerId | None = None
    source: StickerSource | None = None

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_send_content(cls, value):
        if isinstance(value, SendContent):
            return value.model_dump()
        return value

    @field_validator("path")
    @classmethod
    def relative_attachment_path(cls, value):
        return RawContent.relative_attachment_path(value)

    @model_validator(mode="after")
    def check_sticker_source(self):
        if self.type != "file" and (self.as_file or self.image_quality is not None):
            raise ValueError("只有文件内容才能提供 as_file 或 image_quality")
        sources = (self.local_path, self.sticker_id, self.source)
        if self.type != "sticker":
            if any(value is not None for value in sources):
                raise ValueError("只有表情内容才能提供表情来源")
            return self
        if (self.text is not None or sum(value is not None for value in
                (*sources, self.path or self.file_id)) != 1):
            raise ValueError("表情内容须且只能指定一种来源")
        if self.local_path is not None and not Path(self.local_path).is_absolute():
            raise ValueError("表情文件须使用绝对路径")
        return self

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        data = handler(self)
        # 空的新字段不混入旧文字/附件条目；实际展开后的非空元数据全部保留。
        for field in ("path", "name", "mime", "size", "local_path", "sticker_id", "source"):
            if data.get(field) is None:
                data.pop(field, None)
        return data
