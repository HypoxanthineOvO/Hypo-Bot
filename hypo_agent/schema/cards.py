from typing import Annotated, Literal
from pydantic import Field, StringConstraints, model_validator
from .base import Model, Label, Level, Time


class Account(Model):
    channel_id: str
    account: str
    confirmed_ref: str | None = Field(default=None, min_length=5, max_length=120,
        pattern=r"^(?:ask_[A-Za-z0-9_]+|owner-account:[A-Za-z0-9_.:-]+)$", exclude_if=lambda value: value is None)


class Relation(Model):
    node_id: str
    level: Level


JudgeBrief = Annotated[str, Field(min_length=1, max_length=2000)]


class PendingProfileFact(Model):
    field: str
    value: JudgeBrief
    source_ref: str
    status: Literal["未确认"] = "未确认"


class PersonProfile(Model):
    aliases: list[JudgeBrief] = Field(default_factory=list, max_length=16)
    relationship: JudgeBrief | None = None
    role: JudgeBrief | None = None
    is_teacher: bool | None = None
    followup_tier: str | None = None
    priority: Literal["vip", "normal"] | None = None
    interaction_points: list[JudgeBrief] = Field(default_factory=list, max_length=32)
    interaction_guidance: str | None = None
    known_since: Time | None = None
    pending: list[PendingProfileFact] = Field(default_factory=list, max_length=24)


class Person(Model):
    id: str
    name: str
    note: str = ""
    is_owner: bool = False
    accounts: list[Account] = Field(default_factory=list)
    global_level: Level = 0
    relations: list[Relation] = Field(default_factory=list)
    confirmed_by_owner: bool = False
    source_refs: list[str] = Field(default_factory=list)
    profile: PersonProfile | None = None
    pending_accounts: list[Account] = Field(default_factory=list)


def is_vip_person(person: Person | None, priority_tiers=("high", "teacher", "lenient_teacher")) -> bool:
    if person is None:
        return False
    profile = person.profile
    return person.is_owner or bool(profile and (
        profile.priority == "vip" or profile.is_teacher is True
        or profile.followup_tier in priority_tiers
        or any(role in (profile.relationship or "") for role in ("爸", "妈", "父", "母", "家人", "亲人"))
    ))


class NodeCard(Model):
    id: str
    name: str
    kind: Literal["director", "manager", "chat"]
    aliases: list[str] = Field(default_factory=list)
    scope: str
    parent_id: str | None = None
    places: list[str] = Field(default_factory=list)
    base_labels: list[Label] = Field(default_factory=list)
    seen_labels: list[Label] = Field(default_factory=list)
    session_ref: str | None = None
    state: Literal["active", "dormant", "archived"] = "active"


class Rule(Model):
    info_class: str
    min_level: Level
    scope: Literal["global", "node"]
    never: bool = False

    @model_validator(mode="after")
    def unclassified(self):
        if self.info_class == "unclassified" and self.min_level != 4:
            raise ValueError("unclassified 的 min_level 必须为 4")
        return self


class Rhythm(Model):
    window_s: float = Field(default=1, gt=0)
    max_size: int = Field(default=20, ge=1)
    max_wait_s: float = Field(default=5, gt=0)
    cooldown_s: float = Field(default=10, ge=0)
    batch_direct: bool = False


class GroupMemberRole(Model):
    person_id: str = Field(min_length=1, max_length=100)
    role: JudgeBrief | None = None
    known_since: Time | None = None


class PlaceProfile(Model):
    purpose: JudgeBrief | None = None
    tone: JudgeBrief | None = None
    owner_role: JudgeBrief | None = None
    member_count: int | None = Field(default=None, ge=1)
    key_members: list[GroupMemberRole] = Field(default_factory=list, max_length=12)
    known_since: Time | None = None
    pending: list[PendingProfileFact] = Field(default_factory=list, max_length=24)


Attention = Literal["active", "watch", "normal", "folded"]
SpeakPolicy = Literal["silent", "unverified", "authorized"]
MentionFollowupTier = str
WatchTopic = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
PLACE_ATTENTION_FIELDS = {"attention", "digest", "mention_followup_tier", "watch_topics", "digest_hint", "knowledge_capture"}
PLACE_SPEAK_FIELDS = {"speak_policy", "allow_assistant_speak", "chime_in"}


class PlaceCard(Model):
    place_key: str
    title: str
    kind: Literal["direct", "group"]
    peer_person_id: str | None = None
    audience_level: Level = 0
    rhythm: Rhythm | None = None
    profile: PlaceProfile | None = None
    attention: Attention = "normal"
    digest: bool = False
    mention_followup_tier: MentionFollowupTier | None = None
    tags: list[str] = Field(default_factory=list)
    watch_topics: list[WatchTopic] = Field(default_factory=list, max_length=64)
    digest_hint: str = Field(default="", max_length=2000)
    knowledge_capture: bool = False
    allow_assistant_speak: bool | None = None
    speak_policy: SpeakPolicy | None = None
    chime_in: bool = False

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_digest(cls, data):
        if isinstance(data, dict) and data.get("attention") == "digest":
            return {**data, "attention": "watch", "digest": True}
        return data


def effective_speak_policy(place: PlaceCard | None) -> SpeakPolicy:
    if place is None:
        return "unverified"
    if place.speak_policy is not None:
        return place.speak_policy
    return legacy_speak_policy(place.allow_assistant_speak) or "unverified"


def legacy_speak_policy(allow: bool | None) -> SpeakPolicy | None:
    return "authorized" if allow is True else "silent" if allow is False else None


def compatible_speak_fields(fields, *, update=False):
    """Keep both readers in sync and let an explicit new policy take precedence."""
    policy = fields.get("speak_policy")
    if policy is not None or update and "speak_policy" in fields:
        return {**fields, "allow_assistant_speak": {"authorized": True, "silent": False}.get(policy)}
    if update and "allow_assistant_speak" in fields:
        return {**fields, "speak_policy": legacy_speak_policy(fields["allow_assistant_speak"])}
    return fields
