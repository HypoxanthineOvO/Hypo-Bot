"""可确认、可局部修改的判断方式参数。空值表示沿用原行为。"""
from typing import Annotated, Literal
from pydantic import Field, StrictBool
from .base import Model


class FollowUpParameters(Model):
    reply_counts_any: StrictBool | None = None
    cross_conversation_merge: StrictBool | None = None
    merge_window_minutes: int | None = Field(default=None, strict=True, ge=1, le=1440)
    max_extra_reminders: int | None = Field(default=None, strict=True, ge=0)
    cross_platform_merge: StrictBool | None = None


class InterruptParameters(Model):
    blank_ping_important_roles: list[str] | None = None
    night_urgent: Literal["immediate", "normal"] | None = None
    quiet_hours: list[str] | None = None
    busy_mode: Literal["remind_normally", "defer_until_expected_free"] | None = None
    busy_mode_options: list[str] | None = None
    repeat_when: Literal["consequences_worsen", "never"] | None = None


class DeadlineParameters(Model):
    vague_asap_policy: Literal["ask_owner_batch", "unchanged"] | None = None
    owner_question: str | None = Field(default=None, min_length=1, max_length=240)
    structured_update_policy: Literal["record_once", "unchanged"] | None = None


class DelegationParameters(Model):
    identity_request_policy: str | None = None
    promise_policy: str | None = None


DecisionBrief = Annotated[str, Field(min_length=1, max_length=120)]


class ChimeInParameters(Model):
    participation: DecisionBrief | None = None
    silence: DecisionBrief | None = None
    tone: DecisionBrief | None = None


class GuideParameters(Model):
    followup: FollowUpParameters | None = None
    interrupt: InterruptParameters | None = None
    deadline: DeadlineParameters | None = None
    delegation: DelegationParameters | None = None
    chime_in: ChimeInParameters | None = Field(default=None, exclude_if=lambda value: value is None)
    reply_rules: list[DecisionBrief] | None = Field(default=None, max_length=6, exclude_if=lambda value: value is None)


def merge_guide_parameters(old: GuideParameters | None, patch: object) -> object:
    """逐组补字段；显式 null 清除值（或整组），其他字段维持原值。"""
    if not isinstance(patch, dict) or old is None:
        return patch
    result = old.model_dump(exclude_none=True)
    for key, value in patch.items():
        if isinstance(value, dict):
            result[key] = {**result.get(key, {}), **value}
        elif value is None and key in result:
            result.pop(key)
        else:
            result[key] = value
    return result
