from typing import Literal

from pydantic import Field

from .base import Model


class CommentarySayArgs(Model):
    text: str = Field(min_length=1)
    stage: Literal["start", "progress", "waiting"] = "progress"
    target_place: str | None = None


class CommentarySayResult(Model):
    status: Literal["sent", "suppressed", "skipped"]
    snd_id: str | None = None
    reason: str
