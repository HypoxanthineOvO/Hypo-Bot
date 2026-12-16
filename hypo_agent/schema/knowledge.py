"""群知识整理（knowledge_capture）：规则抽出的未确认条目；不进档案表、不进全局检索。"""
from typing import Literal
from pydantic import Field
from .base import Model, Time
from .temporal import SupersedableRecord

KnowledgeCategory = str
KnowledgeStatus = Literal["unconfirmed", "confirmed", "rejected"]


class KnowledgeEvidence(Model):
    evt_id: str
    bat_id: str | None = None
    at: Time
    place_key: str
    speaker: str = ""
    person_id: str | None = None
    quote: str = Field(default="", max_length=1000)


class KnowledgeEntry(SupersedableRecord):
    id: str
    place_key: str
    place_title: str = ""
    category: KnowledgeCategory
    key: str
    title: str
    status: KnowledgeStatus = "unconfirmed"
    evidence: list[KnowledgeEvidence] = Field(default_factory=list)
    person_ids: list[str] = Field(default_factory=list)
    created_at: Time
    updated_at: Time
    decided_at: Time | None = None
    updated_since_decision: bool = False


class KnowledgeResponse(Model):
    enabled: bool
    items: list[KnowledgeEntry]
    counts: dict[str, int] = Field(default_factory=dict)


class KnowledgeDecision(Model):
    item: KnowledgeEntry
