from typing import Literal

from pydantic import Field

from .base import Model, Time


TemporalKind = Literal["stable_fact", "ephemeral_state", "status_snapshot"]
__all__ = ["Freshness", "SupersedableRecord", "TemporalKind", "TemporalRecord"]


class TemporalRecord(Model):
    temporal_kind: TemporalKind | None = Field(default=None, exclude_if=lambda value: value is None,
        description="stable_fact 是长期事实。ephemeral_state 和 status_snapshot 是有时效的旧况记录。")
    as_of: Time | None = Field(default=None, exclude_if=lambda value: value is None,
        description="所述事实的观察时间（带时区），不是入库或编辑时间。")
    expires_at: Time | None = Field(default=None, exclude_if=lambda value: value is None,
        description="超过此时间后仅供查历史（带时区）。")


class SupersedableRecord(TemporalRecord):
    superseded_by: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None,
        description="替代本记录的条目编号，设为 null 可撤销关联。")


class Freshness(Model):
    temporal_kind: TemporalKind | Literal["unclassified", "live_reference"]
    as_of: Time | None = Field(default=None, exclude_if=lambda value: value is None)
    expires_at: Time | None = Field(default=None, exclude_if=lambda value: value is None)
    age_days: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    stale: bool = False
    reason: Literal["superseded", "expired", "aged", "future", "undated"] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    freshness_hint: str
