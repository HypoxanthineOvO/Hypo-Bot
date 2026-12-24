from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
import yaml

from hypo_agent.schema import AgentError, Model


class PolicyOverride(Model):
    combo_threshold: float | None = Field(None, ge=.1, le=1)
    send_threshold: float | None = Field(None, ge=.1, le=1)
    expressive_threshold: float | None = Field(None, ge=.1, le=1)
    max_stickers: int | None = Field(None, ge=1, le=3)
    allow_before_text: bool | None = None
    prompt_hint: str | None = None
    recent_window: int | None = Field(None, ge=0)

    @model_validator(mode="after")
    def thresholds(self):
        if (self.expressive_threshold is not None and self.send_threshold is not None
                and self.expressive_threshold < self.send_threshold):
            raise ValueError("expressive_threshold 须不低于同层 send_threshold")
        return self


class CirclePolicy(PolicyOverride):
    dm: PolicyOverride | None = None
    group: PolicyOverride | None = None


class Policies(Model):
    places: dict[str, PolicyOverride] = Field(default_factory=dict)
    peers: dict[str, PolicyOverride] = Field(default_factory=dict)
    circles: dict[str, CirclePolicy] = Field(default_factory=dict)
    dm: PolicyOverride | None = None
    group: PolicyOverride | None = None


CIRCLE_PRIORITY = ("partner", "family", "vsp_lab", "friends", "classmates")


class StickerSettings(Model):
    combo_threshold: float = Field(default=.80, ge=.1, le=1)
    policies: Policies = Field(default_factory=Policies)
    max_stickers: int = Field(default=1, ge=1, le=3)
    allow_before_text: bool = False
    prompt_hint: str = ""
    recent_window: int = Field(default=6, ge=0)

    catalog_path: str = "stickers/catalog.yaml"
    auto_send: bool = True
    auto_max_local_bytes: int = Field(default=256 * 1024, ge=0,
        description="兼容旧配置，选图按判断器得分排序")
    cloud_saved_quota: int = Field(default=250, ge=0)
    auto_collect: bool = True
    cooldown_s: float = Field(default=120, ge=0)
    messages_per_sticker: int = Field(default=3, ge=1)
    send_threshold: float = Field(default=.64, ge=.1, le=1)
    expressive_threshold: float = Field(default=.80, ge=.1, le=1)
    expressive_tags: list[str] = Field(default_factory=lambda: [
        "调侃", "吐槽", "夸张", "撒娇", "亲昵", "互怼", "高表现力"])
    exclusive_places: list[str] = Field(default_factory=list)
    circles: dict[str, list[str]] = Field(default_factory=dict)
    peer_circle_inherit_exclude: list[str] = Field(default_factory=lambda: ["family"])
    no_collect_others_places: list[str] = Field(default_factory=list)
    formal_places: list[str] = Field(default_factory=list)
    recall_top_k: int = Field(default=20, ge=1, le=255)
    decisions_endpoint: str = "https://generativelanguage.googleapis.com/v1beta/decisions"
    decisions_key_env: str = Field(default="GEMINI_API_KEY", pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    decisions_timeout_s: float = Field(default=2.5, gt=0, le=10)

    @field_validator("decisions_endpoint")
    @classmethod
    def safe_endpoint(cls, value):
        url = urlsplit(value)
        if (url.scheme not in ("http", "https") or not url.hostname
                or url.username is not None or url.password is not None or url.query or url.fragment):
            raise ValueError("Decisions API 地址须为不含凭据的 HTTP(S) URL")
        return value

    @model_validator(mode="after")
    def thresholds(self):
        if self.expressive_threshold < self.send_threshold:
            raise ValueError("expressive_threshold 须不低于 send_threshold")
        return self

    def for_place(self, store, route, *, pairs=None):
        place = store.places.get(route)
        direct = place and place.kind == "direct"
        kind = "dm" if direct else "group"
        rules = self.policies
        layers = [getattr(rules, kind)]
        scopes = place_scopes(route, self, pairs=pairs)
        explicit = scopes & self.circles.keys()
        inherited = set()
        if direct and rules.circles and not isolated(scopes, self):
            inherited = peer_circles(store, route, place, self, pairs=pairs)
        priority = [*CIRCLE_PRIORITY, *sorted(rules.circles.keys() - set(CIRCLE_PRIORITY))]
        for names in (inherited - explicit, explicit):
            for name in reversed(priority):
                if name in names and (rule := rules.circles.get(name)):
                    layers.extend((rule, getattr(rule, kind)))
        if direct and place.peer_person_id:
            layers.append(rules.peers.get(place.peer_person_id))
        layers.extend(rules.places.get(key) for key in reversed(place_routes(route, pairs=pairs)))
        update = {}
        for layer in layers:
            if layer:
                update.update(layer.model_dump(exclude_none=True, exclude={"dm", "group"}))
        if not update:
            return self
        # 同层矛盾在加载时拒绝。跨层合并后，高表现力表情至少满足普通发送阈值。
        update["expressive_threshold"] = max(update.get("expressive_threshold", self.expressive_threshold),
                                             update.get("send_threshold", self.send_threshold))
        return self.model_copy(update=update)

    @classmethod
    def load(cls, directory):
        try:
            doc = (Path(directory) / "stickers.yaml").read_text(encoding="utf-8")
            return cls.model_validate(yaml.safe_load(doc) or {})
        except FileNotFoundError:
            return cls()
        except (OSError, ValueError, yaml.YAMLError) as exc:
            raise AgentError("unavailable", "stickers.yaml 无法读取或格式有误") from exc


def supports_stickers(channel, caps=None):
    if not channel:
        return False
    if caps is not None and caps.can_send_sticker is False:
        return False
    if channel.supports_stickers is not None:
        return channel.supports_stickers
    return bool(caps and caps.can_send_sticker)


def place_routes(route, *, pairs=None):
    channel, _, place_id = route.partition(":")
    peer = (pairs or {}).get(channel)
    if place_id and peer:
        return (route, f"{peer}:{place_id}")
    return (route,)


def place_names(route, *, pairs=None):
    return {*place_routes(route, pairs=pairs), route.partition(":")[2]}


def place_scopes(route, settings, *, pairs=None):
    names = place_names(route, pairs=pairs)
    return names | {circle for circle, places in settings.circles.items() if names.intersection(places)}


def isolated(scopes, settings):
    return "partner" in scopes or bool(scopes.intersection(settings.exclusive_places))


def peer_circles(store, route, place, settings, *, pairs=None):
    channel, _, peer = route.partition(":")
    if not peer or peer == "unknown":
        return set()
    peer_channel = (pairs or {}).get(channel)
    circles = set()
    for circle, places in settings.circles.items():
        if circle == "partner" or circle in settings.peer_circle_inherit_exclude:
            continue
        for group in places:
            if ":" in group and group.partition(":")[0] not in (channel, peer_channel):
                continue
            routes = place_routes(group if ":" in group else f"{channel}:{group}", pairs=pairs)
            if any(_peer_seen_in_group(store, candidate, peer, place.peer_person_id) for candidate in routes):
                circles.add(circle)
                break
    return circles


def _peer_seen_in_group(store, route, peer, person_id):
    channel, _, group = route.partition(":")
    card = store.places.get(route) if person_id else None
    if card and card.kind == "group" and card.profile:
        if any(member.person_id == person_id for member in card.profile.key_members):
            return True
    return store.db.execute("""
        SELECT 1 FROM events
        WHERE json_extract(data,'$.channel_id') = ? AND json_extract(data,'$.place.id') = ?
          AND json_extract(data,'$.place.kind') = 'group' AND json_extract(data,'$.sender.account') = ?
          AND json_extract(data,'$.kind') IN ('message', 'member_joined')
          AND COALESCE(json_extract(data,'$.passive_system'), 0) = 0
        LIMIT 1
    """, (channel, group, peer)).fetchone() is not None


def is_formal(ctx, route, scopes, settings):
    if scopes.intersection({"teacher", "formal", *settings.formal_places}):
        return True
    card = ctx.store.places.get(route)
    if not card:
        return False
    tier = ctx.config.current.routing.followup.rules().get(card.mention_followup_tier)
    peer = ctx.store.persons.get(card.peer_person_id) if card.peer_person_id else None
    return bool(tier and tier.priority) or ctx.switchboard.behavior_formal(peer)


def allowed(sticker, scopes, settings, *, pairs=None):
    if any(scopes.intersection(place_routes(scope, pairs=pairs)) for scope in sticker.scopes if scope != "global"):
        return True
    # Mixed scopes stay restricted even when a circle is renamed or removed.
    return sticker.scopes == ["global"] and not isolated(scopes, settings)
