from typing import Literal
from pydantic import Field
from .base import Model, Time, Error, Confidence
from .events import Tags

SYSTEM_MODULE_ID = "core"
SYSTEM_MODULE_NAME = "核心程序"


class Batch(Model):
    id: str
    place_key: str
    event_ids: list[str]
    opened_at: Time
    closed_at: Time | None = None
    close_reason: Literal["single", "mention", "window", "max_size", "max_wait", "backfill_gap"] | None = None
    tags: Tags | None = None
    status: Literal["open", "closed", "waiting_judge", "routed", "done", "failed"]
    stage: str | None = None
    config_version: int | None = None
    attempts: int = 0
    last_error: Error | None = None


class Refs(Model):
    node_id: str | None = None
    person_id: str | None = None
    dlv_id: str | None = None
    snd_id: str | None = None
    ask_id: str | None = None
    tsk_id: str | None = None
    cap_id: str | None = None


class JournalEntry(Model):
    id: str
    at: Time
    trace_id: str
    evt_id: str | None = None
    module: str
    action: Literal["accept", "batch", "lookup", "judge", "route", "deliver",
                    "tool_call", "session_output", "gate", "send", "ask", "task",
                    "capability", "archive_write", "config_change", "error"]
    summary: str
    detail: dict = Field(default_factory=dict)
    confidence: Confidence | None = None
    outcome: Literal["ok", "skipped", "blocked", "failed"] = "ok"
    duration_ms: float = 0
    config_version: int
    refs: Refs = Field(default_factory=Refs)
