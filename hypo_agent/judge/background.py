"""读取判断服务获准使用的资料投影；生产和离线共用。"""
from dataclasses import dataclass, field

from hypo_agent.schema.base import READONLY_PRIVATE
from hypo_agent.shared.temporal import PROGRESS_TYPES, assess, context_fact

from .brief import safe_brief


def chime_in_rules(ctx, cards, before, accounts):
    from hypo_agent.archive.guidance import match_guides, place_tags
    from .input_privacy import system_brief

    matches = match_guides(ctx, places=(card.place_key for card in cards if card),
                          tags=place_tags(cards), before=before)
    rows = []
    remaining = 480
    for guide, scopes in matches:
        policy = guide.parameters.chime_in if guide.parameters else None
        if not policy:
            continue
        layer = "本群" if scopes[0].startswith("place:") else "标签"
        for field, label in (("participation", "参与"), ("silence", "静默"), ("tone", "参与语气")):
            decision = system_brief(getattr(policy, field), accounts, 120)
            if not decision:
                continue
            row = f"{layer}・{label}：{decision}"
            if len(row) + 1 > remaining:
                return tuple(rows)
            rows.append(row)
            remaining -= len(row) + 1
    return tuple(rows)


def confirmed_place_facts(ctx, place_key, before, accounts, *, at=None):
    from hypo_agent.knowledge import entry_freshness, knowledge_for
    from hypo_agent.store.labels import event_labels, registered_rule

    if not place_key or ctx.is_owner_place(place_key):
        return ()
    at = max(before, at) if at is not None else before
    zone = ctx.timezone()
    facts = []
    for entry in knowledge_for(ctx, place_key=place_key):
        if (entry.status != "confirmed" or entry.updated_since_decision or not entry.decided_at
                or entry.decided_at >= before or entry.category == "contact" or not entry.evidence):
            continue
        if entry.as_of and entry.as_of >= before:
            continue
        freshness = entry_freshness(ctx, entry, at)
        if freshness["stale"]:
            continue
        if any(not (event := ctx.store.events.get(item.evt_id)) or event.occurred_at >= before or any(
                not (rule := registered_rule(ctx.store, label)) or rule.never or rule.scope != "global"
                or rule.min_level > 0 for label in event_labels(ctx.store, event)) for item in entry.evidence):
            continue
        if (text := context_fact(safe_brief(entry.title, accounts), freshness, zone=zone)) and text not in facts:
            facts.append(text)
        if len(facts) == 3:
            break
    return tuple(facts)


@dataclass(frozen=True)
class SpeakerBackground:
    relationship: str = ""
    role: str = ""
    is_teacher: bool | None = None
    interaction_points: tuple[str, ...] = ()
    current_facts: tuple[str, ...] = ()
    priority: str = ""


@dataclass(frozen=True)
class BatchBackground:
    speakers: dict[str, SpeakerBackground] = field(default_factory=dict)
    purpose: str = ""
    owner_role: str = ""
    member_count: int | None = None
    key_members: tuple[tuple[str, str], ...] = ()
    place_facts: tuple[str, ...] = ()


def _known(known_since, before, *, as_of=False):
    if known_since is None:
        return not as_of
    return before is not None and before.utcoffset() is not None and known_since < before


def read_batch_background(store, messages, place_key, place_kind, before, last_at, *, extra_accounts=(), fallback_role="",
                          as_of=False, person_overrides=None, static_members=(), confirmed_facts=(),
                          fallback_place_profile=None, followup_cfg=None, freshness_at=None, zone=None):
    wanted = {m.person_id for m in messages if m.person_id}
    accounts = set(store.account_names()) | set(extra_accounts)

    def clean(value):
        return safe_brief(value, accounts)

    public_classes = {r.info_class for r in store.rules.list()
                      if r.info_class != READONLY_PRIVATE and r.scope == "global" and r.min_level == 0 and not r.never}
    at = max(last_at, freshness_at) if last_at is not None and freshness_at is not None else last_at
    allowed = []
    for card in store.scoped_judge_objects(wanted, place_key, before, at):
        if (not card.labels or any(label.info_class not in public_classes or label.node_id is not None
                                    for label in card.labels) or (card.as_of and card.as_of >= before)):
            continue
        fact = card.judge_context
        fallback = "status_snapshot" if card.type in PROGRESS_TYPES else None
        freshness = assess(card, at, fallback_kind=fallback, observed_at=fact.observed_at,
                           superseded=bool(card.superseded_by))
        if text := context_fact(clean(fact.summary), freshness, zone=zone):
            allowed.append((fact, text))
    speakers = {}
    for person_id in sorted(wanted):
        person = store.persons.get(person_id)
        profile = person.profile if person else None
        if profile and not _known(profile.known_since, before, as_of=as_of):
            profile = None
        if person_overrides and person_id in person_overrides:
            profile = person_overrides[person_id]
        facts = tuple(dict.fromkeys(text for fact, text in allowed if person_id in fact.person_ids))[:3]
        if profile:
            if followup_cfg is not None and person is not None:
                from hypo_agent.followup import tier_name

                priority = tier_name(person.model_copy(update={"profile": profile}), followup_cfg)
            else:
                priority = profile.followup_tier or ("teacher" if profile.is_teacher else profile.priority)
            speakers[person_id] = SpeakerBackground(clean(profile.relationship), clean(profile.role), profile.is_teacher,
                tuple(text for point in profile.interaction_points if (text := clean(point))), facts, clean(priority))
        elif facts:
            speakers[person_id] = SpeakerBackground(current_facts=facts)

    place = store.places.get(place_key)
    profile = place.profile if place and place.kind == place_kind else None
    if profile is None and place_kind == "group":
        profile = fallback_place_profile
    place_known = profile and _known(profile.known_since, before, as_of=as_of)
    members = []
    # 群级描述和成员各有时间；缺少群级描述日期不应抹掉成员自己的证据。
    if profile and place_kind == "group" and (as_of or place_known):
        for member in profile.key_members:
            seen = _known(member.known_since, before, as_of=as_of) or (
                member.known_since is None and member.person_id in static_members)
            if seen and (p := store.persons.get(member.person_id)) and (name := clean(p.name)):
                current_role = member.role or (p.profile.role if p.profile else "")
                members.append((name, clean(current_role)))
    return BatchBackground(speakers=speakers, purpose=clean(profile.purpose) if place_known and place_kind == "group" else "",
        owner_role=(clean(profile.owner_role) if place_known else "") or ("" if as_of else clean(fallback_role)),
        member_count=profile.member_count if place_known and place_kind == "group" else None,
        key_members=tuple(dict.fromkeys(members)),
        place_facts=tuple(dict.fromkeys([*(text for fact, text in allowed if place_key in fact.place_keys),
                                        *confirmed_facts]))[:6])
