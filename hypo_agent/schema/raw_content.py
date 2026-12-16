from pathlib import PurePosixPath
from typing import Literal
from pydantic import Field, field_validator, model_serializer, model_validator
from .base import Model, Content


class RawContent(Model):
    type: Literal["text", "voice", "image", "file"]
    text: str | None = None
    path: str | None = None
    name: str | None = None
    mime: str | None = None
    size: int | None = Field(default=None, ge=0)

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_text_content(cls, value):
        # 保持旧的纯文字调用兼容；附件仍由信箱按 path 登记为 FileRef。
        if isinstance(value, Content):
            return {"type": value.type, "text": value.text}
        return value

    @field_validator("path")
    @classmethod
    def relative_attachment_path(cls, value):
        if value is not None:
            path = PurePosixPath(value)
            if not value or path.is_absolute() or ".." in path.parts or "\\" in value:
                raise ValueError("附件路径必须是 data/files/ 内的相对路径")
        return value

    @model_serializer(mode="wrap")
    def serialize(self, handler):
        # 不把空的附件元数据带入旧的纯文字事件接线实现。
        return {key: value for key, value in handler(self).items() if value is not None}
