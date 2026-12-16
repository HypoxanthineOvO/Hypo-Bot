"""Temporary owner instructions. Resolve all targets before replacing an existing window."""
from datetime import timedelta

from hypo_agent.schema import AgentError, OwnerDelegationResult
from hypo_agent.shared.owner_state import DELEGATION_KEY, active_delegation
from hypo_agent.shared.paired_places import paired_direct_assistant_place, stand_in_pairs
from hypo_agent.shared.provenance import _is_all_owner_delivery
from hypo_agent.shared.secrets import redact_secrets


def _targets(ctx, args):
    ids = list(args.target_person_ids)
    if args.target_names:
        people = ctx.store.persons.list(limit=None)
        for name in args.target_names:
            matches = [p.id for p in people if name.strip() and name.strip().casefold() in {
                alias.strip().casefold() for alias in (p.name, *(p.profile.aliases if p.profile else []))}]
            if len(matches) != 1:
                raise AgentError("invalid_request", "委托对象没有唯一匹配，请核实后指定人物编号")
            ids.extend(matches)
    for person_id in ids:
        person = ctx.store.persons.get(person_id)
        if not person or person.is_owner or not person.confirmed_by_owner:
            raise AgentError("invalid_request", "委托对象须为本人已确认的联系人")
    return list(dict.fromkeys(ids))


def owner_delegation(ctx, node, delivery, args):
    if (node.kind != "director" or delivery.expect == "note" or delivery.origin_dlv_id
            or not delivery.events or not _is_all_owner_delivery(ctx, delivery)
            or any(e.kind != "message" or e.passive_system or not e.place or e.place.kind != "direct"
                   or (e.channel_id != "console" and (e.seen_from != "assistant" or e.from_self))
                   for e in delivery.events)):
        raise AgentError("forbidden", "仅主任可处理本人私聊交代的代接委托")
    enabled = ctx.config.current.routing.stand_in.enabled
    now = ctx.now()
    if args.action == "set":
        if not enabled:
            raise AgentError("unavailable", "尚未开启跨号代接")
        try:
            until = args.until or now + timedelta(minutes=args.duration_minutes)
        except OverflowError:
            raise AgentError("invalid_request", "委托时长无效") from None
        if until <= now:
            raise AgentError("invalid_request", "委托截止时间必须晚于现在")
        ctx.gate.meta_put(DELEGATION_KEY, dict(active=True, reason=redact_secrets(args.reason.strip()),
            mode=args.mode, until=until.isoformat(), created_at=now.isoformat(),
            target_person_ids=_targets(ctx, args), instructions=redact_secrets(args.instructions)))
    elif args.action == "clear":
        ctx.gate.meta_put(DELEGATION_KEY, {"active": False})
    delegation = active_delegation(ctx, now)
    active = bool(delegation and enabled)
    names, warnings = [], []
    if active:
        writable = {source for source, target in stand_in_pairs(ctx).items() if ctx.outbound.cached_can_send(target)}
        if not writable:
            warnings.append("当前没有已确认可发送的配对助手渠道，请核对私聊配对和助手渠道的发送能力。")
        for pid in delegation["target_person_ids"]:
            person = ctx.store.persons.get(pid)
            if not person or person.is_owner or not person.confirmed_by_owner:
                warnings.append("有委托对象不再是已确认的联系人。")
                continue
            names.append(person.name)
            if not any(a.channel_id in writable and paired_direct_assistant_place(
                    ctx, f"{a.channel_id}:{a.account}", person=person) for a in person.accounts):
                warnings.append(f"未找到可向「{person.name}」发送消息的配对助手私聊。")
    return OwnerDelegationResult(enabled=enabled, active=active, ready=active and not warnings,
                                 warnings=warnings, delegation=delegation, target_names=names)
