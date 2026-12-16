"""适配器内部的部分发送回执。附件序号从零开始，不受正文拆段影响。"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


PARTIAL_SEND_HEADER = "X-Hypo-Partial-Send"


class PartialSend(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    accepted_parts: int = Field(ge=1)
    failed_kind: Literal["text", "image", "file", "sticker", "voice", "video", "media_batch",
                         "link", "music", "contact_card", "pat", "group_note"]
    confirmed_not_sent: bool
    file_index: int | None = Field(default=None, ge=0)
