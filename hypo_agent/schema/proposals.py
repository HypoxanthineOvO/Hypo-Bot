from typing import Literal
from pydantic import Field
from .base import Model, Label, Level
from .cards import Account, Relation, Rhythm, PersonProfile, PlaceProfile, Attention, MentionFollowupTier, WatchTopic, SpeakPolicy


class PersonDraft(Model):
    id: str | None = None
    name: str | None = None
    note: str | None = None
    accounts: list[Account] | None = None
    global_level: Level | None = None
    relations: list[Relation] | None = None
    confirmed_by_owner: bool | None = None
    is_owner: bool | None = None
    source_refs: list[str] | None = None
    profile: PersonProfile | None = None
    pending_accounts: list[Account] | None = None


class NodeDraft(Model):
    id: str | None = None
    name: str | None = None
    kind: Literal["director", "manager", "chat"] | None = None
    aliases: list[str] | None = None
    scope: str | None = None
    parent_id: str | None = None
    places: list[str] | None = None
    base_labels: list[Label] | None = None
    state: Literal["active", "dormant", "archived"] | None = None


class PlaceDraft(Model):
    place_key: str
    title: str | None = None
    kind: Literal["direct", "group"] | None = None
    peer_person_id: str | None = None
    audience_level: Level | None = None
    rhythm: Rhythm | None = None
    profile: PlaceProfile | None = None
    attention: Attention | None = None
    digest: bool | None = None
    mention_followup_tier: MentionFollowupTier | None = None
    tags: list[str] | None = None
    watch_topics: list[WatchTopic] | None = Field(default=None, max_length=64)
    digest_hint: str | None = Field(default=None, max_length=2000)
    knowledge_capture: bool | None = None
    allow_assistant_speak: bool | None = None
    speak_policy: SpeakPolicy | None = None
    chime_in: bool | None = None
