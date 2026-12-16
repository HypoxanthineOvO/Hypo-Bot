"""Structured decision facts carried by owner-facing notifications."""
from pydantic import Field

from .base import Model


class DecisionNotice(Model):
    """The facts an owner needs to decide on a notification; renderers adapt them per channel."""
    title: str = ""
    summary: str = ""
    who: str = ""
    when_or_deadline: str = ""
    amount_or_metric: str = ""
    impact: str = ""
    action: str = ""
    facts: list[str] = Field(default_factory=list)
    source: str = ""
    link: str = ""
