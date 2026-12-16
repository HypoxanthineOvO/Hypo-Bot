from typing import Annotated, Literal

from pydantic import ConfigDict, Field, StringConstraints
from .base import Model, Time
from .work import Ask
from .archive import DigestItem
from .deadline import DeadlineQuestion
from .notices import DecisionNotice


class AsksResponse(Model):
    items: list[Ask]


class DigestPreviewItem(DigestItem):
    """只用于控制台跳转，持久化的 DigestItem 保持不变。"""
    model_config = ConfigDict(from_attributes=True)
    trace_id: str | None = None


class DigestGroup(Model):
    """attention=digest 的群在晚间汇总里的分群小节；由已有判断结果和原文摘句组成。"""
    place_key: str
    title: str
    message_count: int = Field(ge=0)
    highlights: list[str] = Field(default_factory=list)
    bat_ids: list[str] = Field(default_factory=list)
    evt_ids: list[str] = Field(default_factory=list)
    points: list[str] = Field(default_factory=list)
    hint: str = ""


class DigestResponse(Model):
    items: list[DigestPreviewItem]
    text: str
    asks: list[Ask] = Field(default_factory=list)
    groups: list[DigestGroup] = Field(default_factory=list)
    deadline_questions: list[DeadlineQuestion] = Field(default_factory=list)
    deadline_question_prompt: str = ""


class SayRequest(Model):
    text: str


class SayResponse(Model):
    evt_id: str
    bat_id: str


OpsSeverity = Literal["info", "notice", "alert"]
OpsField = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class OpsEventRequest(Model):
    dedup_key: OpsField
    topic: OpsField
    topic_title: OpsField | None = None
    source: OpsField
    source_label: OpsField | None = None
    text: OpsField
    severity: OpsSeverity
    occurred_at: Time | None = None
    notice: DecisionNotice | None = None


class OpsEventResponse(Model):
    evt_id: str
    bat_id: str
    duplicate: bool = False
    alerted: bool = False


class AnswerRequest(Model):
    choice: str
    note: str | None = None


class AnswerResponse(Model):
    ask: Ask


class AccountVerifyRequest(Model):
    """本人在控制台显式核对一个待核对账号；核对证据由系统生成。"""
    channel_id: str = Field(min_length=1)
    account: str = Field(min_length=1)


class AccountVerifyResponse(Model):
    person_id: str
    journal_id: str
    confirmed_ref: str
    pending_count: int


class DebugClockRequest(Model):
    advance_s: float


class DebugJudgeRequest(Model):
    available: bool


class DebugSessionRequest(Model):
    mode: str


class DebugResponse(Model):
    ok: bool = True
    detail: str = ""


class ReportMeta(Model):
    rel_path: str
    date: str
    title: str
    summary: str = ""
    created_at: str = ""
    tsk_id: str | None = None
    trace_id: str | None = None
    ask_id: str | None = None
    machine: str | None = None
    driver: str | None = None
    model: str | None = None
    report_model: str | None = None
    status: str = "done"
    has_secrets: bool = False


class ReportDetail(ReportMeta):
    markdown: str


class ReportsResponse(Model):
    items: list[ReportMeta]
