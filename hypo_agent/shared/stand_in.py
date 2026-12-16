"""Eligibility shared by owner-mirror routing and two-stage follow-ups."""
from datetime import datetime, timedelta

from .meta import load, save
from .paired_places import paired_direct_assistant_place


def _tier(ctx, person, event, delegation):
    cfg = ctx.config.current.routing.stand_in
    if (not person or person.is_owner or not person.confirmed_by_owner
            or not any(a.channel_id == event.channel_id and a.account == event.sender.account
                       for a in person.accounts)):
        return None
    targets = (delegation or {}).get("target_person_ids")
    if targets:
        return "intimate" if person.id in targets else None
    profile = person.profile
    if profile:
        relationship = " ".join((profile.relationship or "", profile.role or "")).casefold()
        if (profile.followup_tier in cfg.intimate_tiers or any(
                word.strip() and word.strip().casefold() in relationship for word in cfg.intimate_keywords)):
            return "intimate"
    allowed = {s.strip().casefold() for s in ctx.config.current.gate.trusted_requesters if s.strip()}
    trusted = any(s.casefold() in allowed for s in (person.id, person.name, f"{event.channel_id}:{event.sender.account}"))
    if cfg.familiar_allow_confirmed or (cfg.familiar_allow_trusted and trusted):
        return "familiar"
    return None


def _last_message(ctx, place, since, *, from_self):
    channel, _, peer = place.partition(":")
    row = ctx.store.db.execute("""SELECT json_extract(data,'$.occurred_at') FROM events
        WHERE json_extract(data,'$.channel_id')=? AND json_extract(data,'$.place.id')=?
          AND julianday(json_extract(data,'$.occurred_at')) >= julianday(?)
          AND json_extract(data,'$.kind')='message' AND json_extract(data,'$.from_self')=?
          AND NOT coalesce(json_extract(data,'$.passive_system'),0)
        ORDER BY julianday(json_extract(data,'$.occurred_at')) DESC, rowid DESC LIMIT 1""",
        (channel, peer, since.isoformat(), from_self)).fetchone()
    return datetime.fromisoformat(row[0]) if row else None


def remember(ctx, info):
    save(ctx, "stand_in:" + info["source_place"], {
        "at": ctx.now().isoformat(), "target": info["target_place"],
        "window": (info["delegation"] or {}).get("created_at"),
        "source": info["availability"]["source"], "until": info["availability"]["until"],
    })


def _cooling(ctx, now, source, target, availability, last_owner, last_peer):
    previous = load(ctx, "stand_in:" + source)
    if not previous or previous["target"] != target:
        return False
    at = datetime.fromisoformat(previous["at"])
    if not 0 <= (now - at).total_seconds() < ctx.config.current.routing.stand_in.cooldown_s:
        return False
    if previous["window"] != (availability["delegation"] or {}).get("created_at"):
        return False
    if previous["until"] and datetime.fromisoformat(previous["until"]) <= now:
        return False
    if previous["source"] == "sleep" and availability["source"] != "sleep":
        return False
    return not any(stamp and stamp > at for stamp in (last_owner, last_peer))


def candidate(ctx, event, person, *, immediate, matter=None, recheck=False):
    routing = ctx.config.current.routing
    cfg = routing.stand_in
    if (not cfg.enabled or not event or event.kind != "message" or event.seen_from != "owner"
            or event.from_self is not False or event.passive_system or not event.sender
            or not event.place or event.place.kind != "direct" or event.disposition != "accepted"):
        return None
    source = f"{event.channel_id}:{event.place.id}"
    target = paired_direct_assistant_place(ctx, source, event=event, person=person)
    if not target:
        return None
    now = ctx.now()
    availability = ctx.gate.owner_availability(now)
    delegation = availability["delegation"]
    tier = _tier(ctx, person, event, delegation)
    if not tier:
        return None
    hard = availability["state"] == "hard_unavailable"
    targeted = bool(delegation and delegation["target_person_ids"])
    if immediate != (hard or targeted):
        return None
    if (immediate and tier == "familiar" and matter.needs_action < routing.needs_action_threshold
            and matter.category not in ("question", "task")):
        return None

    since = min(event.occurred_at, now - timedelta(seconds=max(cfg.cooldown_s, cfg.owner_recent_in_place_grace_s)))
    owner = _last_message(ctx, source, since, from_self=True)
    peer = _last_message(ctx, target, since, from_self=False)
    if owner and (owner >= event.occurred_at or (now - owner).total_seconds() < cfg.owner_recent_in_place_grace_s):
        return None
    if peer and peer >= event.occurred_at:
        return None
    if not recheck and _cooling(ctx, now, source, target, availability, owner, peer):
        return None

    guidance = ("只用助手号在 target_place 表明助手身份，不冒充本人。"
                "不机械照搬大号原文、不泄露隐私和敏感行程细节，自然承接对方正在说或求助的事。"
                "结合最新 owner_availability 简述本人暂不方便回复的原因，不把推测当事实。"
                "不替本人拍板或承诺。主人已回、已叫停或委托失效就静默结束。")
    guidance += ("按委托和关系自然关心、安抚或协助。" if tier == "intimate" else
                 "仅处理职责内查询、排障或对接，超出范围可说明等本人稍后回复，留静默备忘。")
    if not immediate:
        guidance += "已提醒本人，结合 recent_messages 再判断是否适合代回，不合适就静默结束。"
    return dict(mode="immediate" if immediate else "after_reminder", tier=tier, person_id=person.id,
                availability=availability, source_place=source, target_place=target,
                delegation=delegation, guidance=guidance)


def still_eligible(ctx, delivery, target):
    """Recheck a queued decision against the live pair, delegation and replies before sending."""
    info = delivery.facts["stand_in"]
    if target != info["target_place"] or not delivery.events:
        return False
    person = ctx.store.persons.get(info["person_id"])
    current = candidate(ctx, delivery.events[-1], person, immediate=info["mode"] == "immediate",
                        matter=delivery.tags.matter if delivery.tags else None, recheck=True)
    return bool(current and all(current[key] == info[key] for key in ("target_place", "tier", "delegation")))


def target_node(ctx, target, tags=None):
    for node in ctx.store.nodes.list(limit=None):
        if node.state == "active" and node.kind in ("chat", "manager") and target in node.places:
            return node
    if tags and tags.owner_node:
        top = tags.owner_node[0]
        if top.by == "binding" or top.confidence >= ctx.config.current.routing.direct_threshold:
            node = ctx.store.nodes.get(top.node_id)
            if node and node.state == "active" and node.kind == "manager":
                return node
    return ctx.nodes.director_for(target)
