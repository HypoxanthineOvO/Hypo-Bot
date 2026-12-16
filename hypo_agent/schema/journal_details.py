"""按实际动作记录的明细；写入 JournalEntry.detail 前 model_dump(mode='json')。"""
from typing import Any, Literal
from pydantic import Field
from .base import Model, Time, Level, Confidence, Error
from .adapter_content import AdapterContent
from .delivery import JudgeScore
from .sending import AskContext, Answer
from .work import AskChange


class DetailEntity(Model):
    id: str
    name: str = ""


class DetailLabel(Model):
    info_class: str
    name: str = ""
    node_id: str | None = None
    node_name: str = ""


class JudgeDetail(Model):
    kind: Literal["judge"] = "judge"
    question_id: str
    question: str = ""
    inputs: dict = Field(default_factory=dict)
    options: list[str] = Field(default_factory=list)
    scores: list[JudgeScore] = Field(default_factory=list)
    choice: str | None = None
    confidence: Confidence | None = None
    provider_confidence: Confidence | None = None
    threshold: Confidence | None = None
    model: str | None = None
    latency_ms: float | None = Field(default=None, ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    cached_tokens: int | None = Field(default=None, ge=0)
    request_id: str | None = None
    impl: Literal["real", "fake", "none"] = "none"
    error: Error | None = None


class RouteCheck(Model):
    name: str
    value: Confidence | None
    threshold: Confidence | None
    met: bool | None


class RouteRule(Model):
    number: int = Field(ge=1)
    text: str
    matched: bool = False


class RouteDetail(Model):
    kind: Literal["route"] = "route"
    rules: list[RouteRule] = Field(default_factory=list)
    checks: list[RouteCheck] = Field(default_factory=list)
    rule_number: int | None = None
    rule_text: str = ""
    action: Literal["direct", "director", "record_only", "hold", "core"] | None = None
    error: Error | None = None
    target: DetailEntity | None = None
    unjudged: bool = False


class LookupDetail(Model):
    kind: Literal["lookup"] = "lookup"
    channel: DetailEntity | None = None
    account_display: str = ""
    person: DetailEntity | None = None
    level: Level | None = None
    level_source: Literal["global", "relation", "owner", "unknown"] = "unknown"
    relation_node: DetailEntity | None = None
    is_owner: bool | None = None
    confirmed_by_owner: bool | None = None
    error: Error | None = None


class BatchRhythm(Model):
    window_s: float = Field(ge=0)
    max_size: int = Field(ge=1)
    max_wait_s: float = Field(ge=0)
    cooldown_s: float = Field(ge=0)
    cooldown_applied: bool


class BatchDetail(Model):
    kind: Literal["batch"] = "batch"
    event_count: int | None = Field(default=None, ge=0)
    close_reason: str | None = None
    rhythm: BatchRhythm | None = None
    backfill: bool = False
    backfill_max_lag_s: float | None = Field(default=None, ge=0)
    backfill_gap_s: float | None = Field(default=None, ge=0)
    backfill_insert: bool = False
    error: Error | None = None


class DeliverDetail(Model):
    kind: Literal["deliver"] = "deliver"
    node: DetailEntity
    dlv_id: str
    expect: Literal["reply", "relay", "task", "note"]
    queued_ms: float | None = Field(default=None, ge=0)
    origin_dlv_id: str | None = None
    status: str
    impl: Literal["real", "fake"] | None = None
    backend: str | None = None
    error: Error | None = None


class ToolCallDetail(Model):
    kind: Literal["tool_call"] = "tool_call"
    tool_name: str
    arguments: dict
    result: Any = None
    latency_ms: float | None = Field(default=None, ge=0)
    duplicate: bool = False
    caller_impl: Literal["real", "fake"] | None = None
    caller_backend: str | None = None
    error: Error | None = None


class CapabilityDetail(Model):
    kind: Literal["capability"] = "capability"
    capability: DetailEntity
    arguments: dict
    result_summary: Any = None
    result: Any | None = None
    labels: list[DetailLabel] = Field(default_factory=list)
    transport: Literal["fixture", "http", "mcp"] | None = None
    status: str
    error: Error | None = None


class GateLabelSource(Model):
    label: DetailLabel
    sources: list[Literal["node_default", "delivery_read", "session_seen", "attachment", "session_extra", "origin_request", "capability_result"]]


class GateRecipient(Model):
    kind: Literal["owner", "person", "group", "unknown"]
    person: DetailEntity | None = None
    place: DetailEntity | None = None
    speaker: DetailEntity | None = None


class GateLevelCalculation(Model):
    scope: Literal["global", "node"] | None = None
    place_level: Level | None = None
    fixed_to_node: bool | None = None
    speaker_level: Level | None = None
    person_level: Level | None = None
    result: Level
    explanation: str


class GateRuleCheck(Model):
    label: DetailLabel
    required_level: Level
    recipient_level: Level
    result: Literal["pass", "insufficient", "never"]
    reviewed_relaxation: bool = False
    calculation: GateLevelCalculation


class CapabilityGateCheck(Model):
    capability: DetailEntity
    effect: str | None = None
    gate: str | None = None
    allow_matched: bool | None = None
    args_outside_allow: list[str] = Field(default_factory=list)
    dry_run: bool = False
    owner_approved: bool | None = None


class GateDetail(Model):
    kind: Literal["gate"] = "gate"
    labels: list[GateLabelSource] = Field(default_factory=list)
    recipient: GateRecipient | None = None
    checks: list[GateRuleCheck] = Field(default_factory=list)
    decision: str | None = None
    reason: str = ""
    capability_check: CapabilityGateCheck | None = None
    error: Error | None = None


class SendDetail(Model):
    kind: Literal["send"] = "send"
    channel_kind: Literal["simulated", "real"] | None = None
    channel: DetailEntity | None = None
    place: DetailEntity | None = None
    topic: str | None = None
    content: list[AdapterContent] = Field(default_factory=list)
    adapter_response: Any = None
    attempt: int = Field(ge=0)
    round: int = Field(ge=1)
    status: str
    phase: Literal["intent", "attempt", "recover", "query_intent", "query_result", "result"] | None = None
    round_attempt: int | None = Field(default=None, ge=0)
    error: Error | None = None


class AskBlockedObject(Model):
    kind: Literal["send", "capability", "task"]
    id: str
    name: str = ""


class AskDetail(Model):
    kind: Literal["ask"] = "ask"
    ask_id: str
    code: int
    question: str
    context: AskContext
    options: list[str]
    urgency: Literal["now", "nightly"]
    expires_at: Time
    blocks: AskBlockedObject | None = None
    answer: Answer | None = None
    via: str | None = None
    status: Literal["open", "answered", "expired"]
    change: AskChange | None = None
    close_reason: str | None = None
    phase: Literal["created", "notice", "answered", "expired", "closed"] | None = None
    notice_status: str | None = None
    error: Error | None = None


class SessionOutputDetail(Model):
    kind: Literal["session_output"] = "session_output"
    type: Literal["text", "tool_call", "turn_end", "error"] | None = None
    seq: int | None = Field(default=None, ge=1)
    text: str | None = None
    impl: Literal["real", "fake"] | None = None
    backend: str | None = None


JournalDetail = (JudgeDetail | RouteDetail | LookupDetail | BatchDetail | DeliverDetail
                 | ToolCallDetail | CapabilityDetail | GateDetail | SendDetail | AskDetail
                 | SessionOutputDetail)
