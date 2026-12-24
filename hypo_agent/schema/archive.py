from pydantic import Field, model_validator
from .base import Model, Time, Label
from .cards import JudgeBrief
from .guide_parameters import GuideParameters
from .temporal import SupersedableRecord, TemporalRecord


class Quote(TemporalRecord):
    id: str
    speaker: str
    text: str
    event_id: str
    at: Time
    attached_to: list[str] = Field(default_factory=list)


class JudgeContextFact(Model):
    # 单独批准的简述，不送对象正文、标题、来源或标识。
    summary: JudgeBrief
    person_ids: list[str] = Field(default_factory=list, max_length=12)
    place_keys: list[str] = Field(default_factory=list, max_length=12)
    observed_at: Time
    expires_at: Time

    @model_validator(mode="after")
    def scoped_and_dated(self):
        if not (self.person_ids or self.place_keys) or any(not k.strip() for k in (*self.person_ids, *self.place_keys)):
            raise ValueError("判断简述须关联人物或场所")
        if self.expires_at <= self.observed_at:
            raise ValueError("判断简述有效期须晚于观察时间")
        return self


class ObjectCard(SupersedableRecord):
    id: str
    type: str
    title: str
    body: str
    labels: list[Label] = Field(default_factory=list)
    source_refs: list[str]
    version: int = Field(ge=1)
    updated_at: Time
    judge_context: JudgeContextFact | None = None

    @model_validator(mode="after")
    def require_context_source(self):
        if self.judge_context and (not self.source_refs or any(not ref.strip() for ref in self.source_refs)):
            raise ValueError("判断简述须注明来源")
        return self


class Guide(Model):
    id: str
    title: str = ""
    source_refs: list[str] = Field(default_factory=list)
    applies_to: str = "all"
    scopes: list[str] = Field(default_factory=list)
    body: str
    summary: str | None = None
    parameters: GuideParameters | None = None
    confirmed_at: Time
    version: int = Field(ge=1)


def guide_scopes(guide: Guide) -> tuple[str, ...]:
    def normalize(scope):
        scope = scope.strip()
        if scope in ("all", "global"):
            return "global"
        if ":" not in scope:
            return f"node:{scope}"
        layer, target = scope.split(":", 1)
        target = target.strip()
        if layer == "tag":
            target = target.casefold()
        return f"{layer}:{target}"

    return tuple(dict.fromkeys(normalize(scope) for scope in guide.scopes or [guide.applies_to]))


class StateRef(Model):
    id: str
    title: str
    capability_id: str
    args: dict
    last_read_at: Time | None = None


class FileRef(Model):
    id: str
    path: str
    name: str
    mime: str
    size: int = Field(ge=0)
    labels: list[Label] = Field(default_factory=list)
    origin: str
    original_width: int | None = None
    original_height: int | None = None
    preview_only: bool = False
    asset_id: str | None = None


class DigestItem(Model):
    snd_id: str
    topic: str
    text: str
    from_node: str
    created_at: Time
    sent_at: Time | None = None


class ScheduleState(Model):
    id: str
    next_at: Time
    last_at: Time | None = None
    cron: str | None = None
    tz: str | None = None


class SessionCursor(Model):
    id: str
    seq: int = 0
