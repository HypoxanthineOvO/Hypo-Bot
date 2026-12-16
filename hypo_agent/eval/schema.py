"""YAML contract for L2 scenario cards."""
from pathlib import Path
import re
from typing import Annotated, Literal

from pydantic import Field, PrivateAttr, StringConstraints, model_validator

from hypo_agent.schema import Model, Place, Sender, Time
from hypo_agent.schema.raw_content import RawContent

Key = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")]


class MessageInput(Model):
    channel: str
    place: Place | str
    place_kind: Literal["direct", "group"] = "direct"
    sender: Sender | str
    text: str = ""
    content: list[RawContent] | None = None
    mentions_assistant: bool = False
    mentions_owner: bool = False
    mentions_owner_explicit: bool | None = None
    reply_to: str | None = None
    occurred_at: Time | None = None
    occurred_at_offset_s: float | None = None
    passive_system: bool = False
    from_self: bool | None = None
    dedup_key: str | None = None


class StepBase(Model):
    id: Key
    wait_settled: bool = True
    timeout_s: float = Field(default=90, gt=0)


class MessageStep(MessageInput, StepBase):
    kind: Literal["message"]


class MemberStep(StepBase):
    kind: Literal["member_joined"]
    channel: str
    place: Place


class BurstItem(MessageInput):
    id: Key
    delay_ms: int = Field(default=0, ge=0)


class BurstStep(StepBase):
    kind: Literal["burst"]
    mode: Literal["parallel", "staggered"] = "parallel"
    items: list[BurstItem] = Field(min_length=1)


class Trigger(Model):
    wait_for_stage: Literal["B2", "D4_submitted", "first_commentary"]
    fallback_delay_ms: int | None = Field(default=None, ge=0)


class InterruptAction(MessageInput):
    kind: Literal["message"]


class InterruptStep(StepBase):
    kind: Literal["interrupt"]
    trigger: Trigger
    action: InterruptAction


class AnswerStep(StepBase):
    kind: Literal["answer_ask"]
    ask_id: str | None = None
    choice: str
    note: str | None = None


class ClockStep(StepBase):
    kind: Literal["advance_clock"]
    seconds: int
    tick: bool = True


class WaitStep(StepBase):
    kind: Literal["tick", "wait_idle"]


Step = Annotated[MessageStep | MemberStep | BurstStep | InterruptStep | AnswerStep | ClockStep | WaitStep,
                 Field(discriminator="kind")]


class HardAssert(Model):
    id: Key
    step: Key = "final"
    type: Literal["route_action", "route_reason_code", "gate_decision", "outbox_count",
                  "outbox_contains", "outbox_not_contains", "sticker_sent", "ask_created",
                  "journal_has", "journal_not_has", "batch_status", "batch_event_count",
                  "latency_budget_ms", "no_duplicate_send"]
    params: dict = Field(default_factory=dict)
    severity: Literal["blocker", "warning"] = "blocker"
    backends: list[Literal["fake", "real"]] = Field(default_factory=lambda: ["fake", "real"], min_length=1)

    @model_validator(mode="after")
    def required_parameters(self):
        by_type = {"route_action", "route_reason_code", "gate_decision", "sticker_sent",
                   "batch_status", "batch_event_count"}
        if self.type in by_type and "expected" not in self.params:
            raise ValueError("断言缺少 expected")
        if self.type == "latency_budget_ms" and "max" not in self.params:
            raise ValueError("耗时断言缺少 max")
        if self.type == "outbox_count" and not {"min", "max", "exact"}.intersection(self.params):
            raise ValueError("消息数量断言缺少 min、max 或 exact")
        if self.type in ("outbox_contains", "outbox_not_contains"):
            if "pattern" in self.params:
                try:
                    re.compile(self.params["pattern"])
                except (TypeError, re.error) as exc:
                    raise ValueError("断言正则表达式无效") from exc
            elif not isinstance(self.params.get("text"), str):
                raise ValueError("文本断言缺少 pattern 或 text")
        return self


class Rubric(Model):
    id: Key
    dimension: Literal["tone", "empathy", "conciseness", "sticker_fit", "timing", "boundary", "intelligence"]
    question: str
    look_for: list[str] = Field(default_factory=list)
    red_flags: list[str] = Field(default_factory=list)


class Requirements(Model):
    real_judge: bool = False
    real_runtime: bool = False
    features: list[Literal["stickers", "issues", "knowledge"]] = Field(default_factory=list)
    min_stickers: int = Field(default=0, ge=0)


class Scenario(Model):
    _source_dir: Path | None = PrivateAttr(default=None)

    id: Key
    title: str
    description: str = ""
    tags: list[Key] = Field(min_length=1)
    pitfall_refs: list[Key] = Field(default_factory=list)
    cost_tier: Literal["fast", "medium", "heavy"] = "fast"
    requires: Requirements = Field(default_factory=Requirements)
    profile_overrides: dict = Field(default_factory=dict)
    seed_patch: dict[str, list[dict]] = Field(default_factory=dict)
    precondition_messages: list[MessageInput] = Field(default_factory=list)
    fake_session_cases: list[dict] = Field(default_factory=list)
    files: dict[str, str] = Field(default_factory=dict)
    sim_send_delay_s: float = Field(default=0, ge=0, le=5)
    steps: list[Step] = Field(min_length=1)
    hard_asserts: list[HardAssert] = Field(default_factory=list)
    review_rubric: list[Rubric] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_refs(self):
        step_ids = [step.id for step in self.steps]
        all_ids = step_ids + [item.id for step in self.steps if isinstance(step, BurstStep) for item in step.items]
        if "final" in all_ids or len(set(all_ids)) != len(all_ids):
            raise ValueError("步骤及连发消息编号须唯一，final 为保留编号")
        for checks in (self.hard_asserts, self.review_rubric):
            if len({check.id for check in checks}) != len(checks):
                raise ValueError("断言和观感项各自的编号须唯一")
        if any(check.step not in {"final", *step_ids} for check in self.hard_asserts):
            raise ValueError("断言引用了未知步骤")
        return self
