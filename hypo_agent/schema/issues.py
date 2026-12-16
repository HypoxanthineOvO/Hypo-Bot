from typing import Literal

from pydantic import Field

from .base import Model, Time


IssueLevel = Literal["L1", "L2", "L3", "L4"]
IssueStatus = Literal["open", "investigating", "ready_for_verify", "closed"]
ActiveIssueStatus = Literal["open", "investigating", "ready_for_verify"]


class IssueEvidence(Model):
    trace_id: str | None = None
    bat_id: str | None = None
    dlv_id: str | None = None
    channel_id: str | None = None
    place_key: str | None = None
    place_title: str | None = None
    speaker: str | None = None
    raw_messages: list[str] = Field(default_factory=list)
    judge_summary: list[dict] = Field(default_factory=list)
    route_summary: dict | None = None
    tool_errors: list[dict] = Field(default_factory=list)
    config_version: int | None = None
    git_sha: str | None = None
    captured_at: Time


class IssueRecord(Model):
    id: str
    seq: int
    level: IssueLevel = "L3"
    status: IssueStatus = "open"
    title: str
    description: str
    expected_behavior: str = ""
    source_channel: str | None = None
    tags: list[str] = Field(default_factory=list)
    evidence: IssueEvidence | None = None
    notes: list[dict] = Field(default_factory=list)
    resolution: str | None = None
    regression_candidate: dict | None = None
    created_at: Time
    updated_at: Time
    closed_at: Time | None = None


class IssueCreateArgs(Model):
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    level: IssueLevel = "L3"
    expected_behavior: str = ""
    source_channel: str | None = None
    tags: list[str] = Field(default_factory=list)
    trace_id: str | None = None
    bat_id: str | None = None
    dlv_id: str | None = None
    place_key: str | None = None
    query: str | None = None


class IssueUpdateFields(Model):
    status: ActiveIssueStatus | None = None
    title: str | None = Field(default=None, min_length=1)
    description: str | None = Field(default=None, min_length=1)
    level: IssueLevel | None = None
    expected_behavior: str | None = None
    tags: list[str] | None = None
    note: str | None = Field(default=None, min_length=1)


class IssueUpdateArgs(IssueUpdateFields):
    issue_id: str = Field(min_length=1)


class IssueCloseFields(Model):
    resolution: str = Field(min_length=1)
    save_regression: bool = False


class IssueCloseArgs(IssueCloseFields):
    issue_id: str = Field(min_length=1)


class IssueListArgs(Model):
    status: IssueStatus | None = None
    level: IssueLevel | None = None
    limit: int = Field(default=50, ge=1, le=200)


class IssueResult(Model):
    id: str
    seq: int
    level: IssueLevel
    status: IssueStatus
    title: str


class IssueListResult(Model):
    items: list[IssueResult]
    total_count: int


class IssueBoardResult(Model):
    text: str
    open_count: int
    total_count: int
