from typing import Literal
from pydantic import Field
from .base import Model, Label
from .capabilities import Capability
from .work import Task, Ask
from .delivery import ContextMessage, OpenAskSummary, Delivery
from .temporal import Freshness


class ArchiveItem(Model):
    id: str
    kind: str
    data: dict
    labels: list[Label]
    source_refs: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    status: Literal["superseded"] | None = Field(default=None, exclude_if=lambda value: value is None)
    supersedes: str | None = Field(default=None, exclude_if=lambda value: value is None)
    superseded_by: str | None = Field(default=None, exclude_if=lambda value: value is None)
    freshness: Freshness | None = Field(default=None, exclude_if=lambda value: value is None)


class ArchiveSearchResult(Model):
    items: list[ArchiveItem]


class ArchiveReadResult(Model):
    item: ArchiveItem


class ContextMessagesResult(Model):
    items: list[ContextMessage]
    total_matched: int = 0
    truncated: bool = False


class ContextNoticesResult(Model):
    notices: list[ContextMessage]
    by_node: dict[str, int] = Field(default_factory=dict)
    open_asks: list[OpenAskSummary] = Field(default_factory=list)


class ArchiveWriteResult(Model):
    id: str
    version: int
    status: Literal["applied", "waiting_ask"] = "applied"
    ask_id: str | None = None


class CapabilityListResult(Model):
    capabilities: list[Capability]


class CapabilityCallResult(Model):
    status: Literal["ok", "waiting_ask"]
    data: dict | None = None
    labels: list[Label] = Field(default_factory=list)
    ask_id: str | None = None


class OutboxSendResult(Model):
    snd_id: str
    status: str
    reason: str


class AskOwnerResult(Model):
    ask_id: str


class TaskResult(Model):
    task: Task


class TaskListResult(Model):
    tasks: list[Task]


class HandoffResult(Model):
    dlv_id: str
    node_id: str


class WorkerSpawnResult(Model):
    tsk_id: str


class WorkerInjectResult(Model):
    tsk_id: str
    queued: bool
    status: str


class ProposeResult(Model):
    id: str
    status: Literal["applied", "waiting_ask"]
    ask_id: str | None = None


class AskAnswerResult(Model):
    ask: Ask
