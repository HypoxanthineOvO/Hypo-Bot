"""“等回复，没回就催”计时候选；按批次一事一条，存于 meta。"""
from typing import Literal
from pydantic import Field
from .base import Model, Time, Confidence

FollowUpTier = str
FollowUpStatus = Literal["waiting", "replied", "overdue", "lapsed", "cancelled"]
FollowUpTrigger = Literal["judge", "mention", "stand_in"]
FollowUpStop = Literal["owner_replied", "assistant_replied", "reminder_dry_run", "reminder_held", "reminder_failed",
                       "reminder_sent", "director_notified", "backfill_overdue", "recovered_overdue", "folded"]


class FollowUp(Model):
    id: str
    bat_id: str
    place_key: str
    place_title: str = ""
    person_id: str | None = None
    person_name: str = ""
    question_evt_id: str
    related_question_evt_ids: list[str] = Field(default_factory=list)
    matter_ref: str | None = None  # 预留给可验证的事项标识；发信人和时间窗不产生标识。
    question_text: str = ""
    probability: Confidence
    tier: FollowUpTier
    timeout_s: int = Field(gt=0)
    started_at: Time
    due_at: Time
    created_at: Time
    backfill: bool = False
    status: FollowUpStatus = "waiting"
    stop_reason: FollowUpStop | None = None
    stopped_at: Time | None = None
    dlv_id: str | None = None
    stand_in_due_at: Time | None = None
    stand_in_status: Literal["pending", "previewed", "triggered", "cancelled"] | None = None
    stand_in_dlv_id: str | None = None
    snd_id: str | None = None
    send_status: str | None = None
    replied_at: Time | None = None
    reply_evt_id: str | None = None
    related_bat_ids: list[str] = Field(default_factory=list)
    triggers: list[FollowUpTrigger] = Field(default_factory=lambda: ["judge"])
    config_version: int | None = None


class FollowUpView(FollowUp):
    reply_after_due_s: float | None = None
    reply_delay_s: float | None = None


class FollowUpStats(Model):
    total: int = 0
    waiting: int = 0
    replied_in_time: int = 0
    replied_late: int = 0
    reminded: int = 0
    reminded_then_replied: int = 0
    reminded_no_reply: int = 0
    lapsed: int = 0
    cancelled: int = 0
    by_tier: dict[str, int] = Field(default_factory=dict)
    reminded_by_tier: dict[str, int] = Field(default_factory=dict)
    by_trigger: dict[str, int] = Field(default_factory=dict)
    reminded_by_trigger: dict[str, int] = Field(default_factory=dict)
    by_place: dict[str, int] = Field(default_factory=dict)
    reminded_by_place: dict[str, int] = Field(default_factory=dict)


class FollowUpSetting(Model):
    key: str
    value: bool | int | str
    guide_id: str | None = None
    active: bool = True


class FollowUpsResponse(Model):
    enabled: bool
    dry_run: bool
    items: list[FollowUpView]
    stats: FollowUpStats
    settings: list[FollowUpSetting] = Field(default_factory=list)
