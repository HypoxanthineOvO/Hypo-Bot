from typing import Literal
from pydantic import Field, model_validator
from .base import Model, Time


class DeadlineReport(Model):
    kind: Literal["vague_asap", "explicit"]
    event_id: str
    title: str = Field(min_length=1, max_length=120, pattern=r"\S")
    due_at: Time | None = None
    for_event_id: str | None = None  # 本人答复时，可指向先前待问项的来源。

    @model_validator(mode="after")
    def validate_kind(self):
        if (self.kind == "explicit") != (self.due_at is not None):
            raise ValueError("模糊时限无日期；明确截止需要带时区的日期时间")
        if self.for_event_id and self.kind != "explicit":
            raise ValueError("只有明确截止才能关闭先前待问项")
        return self


class DeadlineObservation(DeadlineReport):
    bat_id: str
    recorded_by: str
    recorded_at: Time
    version: int = Field(ge=1)


class DeadlineQuestion(Model):
    event_id: str
    bat_id: str
    title: str
