import hashlib
from hypo_agent.behavior import RouteView
from hypo_agent.behavior.plugins import ChimeIn
from hypo_agent.realtime import greeting, pending_ask, superseded
from hypo_agent import followup
from hypo_agent.shared import stand_in
from hypo_agent.shared.paired_places import paired_assistant_place, paired_channel
from hypo_agent.judge.actions import LOOK
from hypo_agent.schema import Delivery, NodeCard, Route, effective_speak_policy, is_vip_person, new_id
from hypo_agent.store.labels import TimelineAttachments, event_labels
from hypo_agent.voice_turn import VOICE_INSTRUCTION, is_voice_turn, save_batch_result
from .sending import quick_ack
from .event_summary import internal_summary
from .state import is_inbound_assistant_direct, load
from .route_detail import ASSISTANT_DIRECT_REASON, routing_detail
from .unjudged import OWNER_BYPASS_REASON


GROUP_CONFIRMATION = "群内成员点名助手，群发言权限或发言人身份尚未核实"
GROUP_VIP = "已授权群内的重要联系人点名助手，优先处理"
GROUP_SERIOUS = "已授权群内成员认真点名助手，按问题处理"
GROUP_PLAYFUL = "已授权群内成员开玩笑点名助手，请在原群接一两句"
GROUP_TROLL = "涉嫌故意捣乱或诱导越权，暂不回应"
GROUP_SILENT_UNJUDGED = "静默群点名助手，判断器不可用，先记录"
GROUP_CHIME_IN = ChimeIn.reason
PAIRED_MENTION_DUPLICATE = "助手同群渠道已接管点名，本条仅记流水账"
PAIRED_MESSAGE_DUPLICATE = "助手同群渠道已接管该消息，本条仅记流水账"
FOLLOWUP_OWNER_REPLIED = "本人已回复，没回就催已闭环，只记流水账"
FOLLOWUP_WAITING = "已交没回就催计时，等待本人回复"
FOLLOWUP_ONLY_RECORD = "仅需等待本人回复，只记流水账"
GROUP_RULES = {
    GROUP_CONFIRMATION: 8, GROUP_VIP: 9, GROUP_SERIOUS: 9,
    GROUP_PLAYFUL: 9, GROUP_TROLL: 10, GROUP_SILENT_UNJUDGED: 11,
    GROUP_CHIME_IN: 12,
}


def clear_target(tags, cfg):
    top = tags.owner_node[0] if tags.owner_node else None
    return top if top and (top.by == "binding" or top.confidence >= cfg.direct_threshold) else None


def group_mention_route(tags, cfg, director_id, place, person, *, unjudged=False):
    if not place or place.kind != "group" or tags.from_owner or not tags.to_assistant:
        return None
    policy = effective_speak_policy(place)
    if policy == "silent":
        return Route(action="record_only", reason=GROUP_SILENT_UNJUDGED) if unjudged else None
    if policy == "unverified" or not (tags.person.known and person and person.confirmed_by_owner):
        return Route(action="director", node_id=director_id, reason=GROUP_CONFIRMATION)
    needed = tags.matter.needs_action >= cfg.needs_action_threshold
    intent = tags.mention_intent
    if behavior_formal(person, cfg.followup):
        reason = GROUP_VIP if intent != "filler" or needed else None
    else:
        if intent == "troll_or_inject" and not needed:
            return Route(action="record_only", reason=GROUP_TROLL)
        reason = {"serious": GROUP_SERIOUS, "playful": GROUP_PLAYFUL}.get(intent)
    if reason:
        top = clear_target(tags, cfg)
        return Route(action="direct" if top else "director", node_id=top.node_id if top else director_id, reason=reason)
    return None


def paired_chime_in_card(ctx, place_key, last_event):
    paired = paired_assistant_place(ctx, place_key)
    if not paired:
        return None
    assistant = paired_channel(ctx, last_event.channel_id, "assistant", place=place_key)
    if assistant and (not last_event.sender or last_event.sender.account != assistant.self_account):
        return ctx.store.places.get(paired)
    return None


def can_chime_in(tags, place, last_event, *, paired_assistant_card=None):
    if (not place or place.kind != "group" or tags.to_assistant or not last_event
            or last_event.seen_from not in ("assistant", "owner") or last_event.from_self or last_event.passive_system):
        return False
    target = place if last_event.seen_from == "assistant" else paired_assistant_card
    return bool(target and target.kind == "group" and effective_speak_policy(target) == "authorized"
                and target.chime_in is True)


def behavior_formal(person, followup_cfg):
    if not person or person.is_owner:
        return False
    priority_tiers = {name for name, rule in followup_cfg.rules().items() if rule.priority}
    return is_vip_person(person, priority_tiers) or followup.explicit_tier(person, followup_cfg) in priority_tiers


async def behavior_route(ctx, batch, events, cfg, selected, director, place, person, paired_card):
    event = events[-1]
    if not event.place:
        return selected, batch.place_key
    host = ctx.behavior
    group = bool(place and place.kind == "group")
    chime = (selected.action == "record_only" and selected.reason in ("无需动作，只记流水账", FOLLOWUP_WAITING, FOLLOWUP_ONLY_RECORD)
             and batch.tags.chime_in in ("help_or_fix", "tech_nudge", "praise_or_vibe")
             and can_chime_in(batch.tags, place, event, paired_assistant_card=paired_card))
    emotion = bool(group and effective_speak_policy(place) == "authorized" and person and person.confirmed_by_owner
                   and selected.reason != GROUP_CONFIRMATION)
    reply_place = paired_card.place_key if chime and paired_card else batch.place_key
    conversation = ctx.switchboard.behavior_conversation(batch.place_key)
    protections = host.protections(events, batch.tags, cfg)
    if selected.reason == GROUP_CONFIRMATION:
        protections += ("confirmation",)
    view = RouteView(meta=host.meta(batch.id, reply_place, config_version=batch.config_version,
                        evt_id=event.id, bat_id=batch.id, conversation_key=conversation),
        messages=tuple(host.message(item, conversation_key=conversation, config_version=batch.config_version)
                       for item in events if item.place), action=selected.action, route_reason=selected.reason,
        reply_place=reply_place, eligible_optional_reply=bool(chime or (emotion and selected.reason == GROUP_TROLL)),
        chime_signal=bool(chime),
        emotion_eligible=emotion, formal=host.formal(batch.place_key, person) if emotion else False,
        intent=batch.tags.mention_intent, exempt_reasons=protections)
    # Keep route ownership and destination selection in Switchboard.
    vote = await host.before_route_dispatch(view)
    if vote.kind == "suppress":
        return Route(action="record_only", reason=vote.reason, reason_code=vote.reason_code), reply_place
    if vote.kind == "offer_reply":
        top = clear_target(batch.tags, cfg.routing)
        return Route(action="direct" if top else "director", node_id=top.node_id if top else director.id,
                     reason=vote.reason, reason_code=vote.reason_code), reply_place
    return selected, batch.place_key


def choose_route(tags, cfg, director_id, *, internal_to=None, internal=False, available=True, place=None, person=None,
                 last_event=None,
                 followup_handled=False, followup_reason=None):
    if internal:
        target = internal_to or director_id
        return Route(action="director" if target == director_id else "direct", node_id=target,
                     reason="按内部事件指定的去处分流")
    if tags.from_owner and tags.to_assistant:
        return Route(action="director", node_id=director_id, reason="本人对助手说的话交主任")
    if not available:
        return Route(action="hold", reason="判断器不可用，等待补判")
    if group_route := group_mention_route(tags, cfg, director_id, place, person):
        return group_route
    top = clear_target(tags, cfg)
    if is_inbound_assistant_direct(last_event) and not last_event.passive_system:
        return Route(action="direct" if top else "director", node_id=top.node_id if top else director_id,
                     reason=ASSISTANT_DIRECT_REASON)
    needed = not followup_handled and tags.matter.needs_action >= cfg.needs_action_threshold
    if top and needed:
        return Route(action="direct", node_id=top.node_id, reason="归属明确且需要处理")
    if needed:
        return Route(action="director", node_id=director_id, reason="需要处理，交主任确认归属或发言人")
    if followup_handled:
        return Route(action="record_only", reason=followup_reason or FOLLOWUP_ONLY_RECORD)
    return Route(action="record_only", reason="无需动作，只记流水账")


def internal_target(ctx, event):
    payload = event.payload or {}
    if event.kind == "task_report":
        task = ctx.store.tasks.get(payload.get("tsk_id", ""))
        return task.owner_node if task else "director"
    return payload.get("to", "director")


def record_internal_route(ctx, batch, event, cfg, node_id=None):
    # 分流是执行前的意图；重试或重启时沿用同一条，不提前标记 B4 完成。
    with ctx.store.transaction():
        recorded = ctx.store.journal.list(trace_id=batch.id, module="B4", action="route", limit=1)
        detail = routing_detail(ctx, batch, event, cfg, core=node_id is None)
        entry = None if recorded else ctx.entry(batch.id, "B4", "route", batch.tags.route.reason,
            refs={"node_id": node_id} if node_id else {}, config_version=batch.config_version,
            detail=detail.model_dump(mode="json"))
        ctx.store.batches.put(batch, entry)


async def fast_route(ctx, batch, events, cfg):
    if (len(events) != 1 or not (text := greeting(events[0]))
            or pending_ask(ctx, batch.place_key, batch.tags.from_owner)):
        return False
    event = events[0]
    node_id = "nd_fast_" + hashlib.sha256(batch.place_key.encode()).hexdigest()[:24]
    selected = Route(action="direct", node_id=node_id, reason="私聊问候，直接回应", reason_code="lightweight_chat")
    existing = ctx.store.deliveries.list(trace_id=batch.id, limit=1)
    batch.tags.route = selected
    delivery = existing[0] if existing else Delivery(id=new_id("dlv"), trace_id=batch.id, node_id=node_id,
        events=events, tags=batch.tags, expect="reply", reply_place=batch.place_key,
        facts={"lightweight_reply": text})
    if not existing:
        place = ctx.store.places.get(batch.place_key)
        person_id = batch.tags.person.person_id
        person = ctx.store.persons.get(person_id) if person_id else None
        selected, _ = await behavior_route(ctx, batch, events, cfg, selected, ctx.nodes.director(),
                                          place, person, None)
        if superseded(ctx, batch.id):
            return True
        if selected.action == "record_only":
            batch.tags.route = selected
            batch.status, batch.stage = "done", "B4"
            ctx.store.batches.put(batch, ctx.entry(batch.id, "B4", "route", selected.reason, outcome="skipped",
                config_version=batch.config_version, detail={"reason_code": selected.reason_code}))
            return True
    with ctx.store.transaction():
        if not ctx.store.nodes.get(node_id):
            ctx.store.nodes.put(NodeCard(id=node_id, kind="chat", name="轻量问候", scope="原会话的简短问候",
                places=[batch.place_key], state="dormant"))
        ctx.store.deliveries.put(delivery)
    entry = ctx.entry(batch.id, "B4", "route", selected.reason,
        refs={"node_id": node_id, "dlv_id": delivery.id}, config_version=batch.config_version,
        detail={"reason_code": selected.reason_code})
    await dispatch_delivery(ctx, batch, delivery, entry)
    return True


async def dispatch_delivery(ctx, batch, delivery, entry):
    await ctx.runtime.deliver(delivery)
    if not superseded(ctx, batch.id):
        batch.status, batch.stage = "routed", "B4"
        ctx.store.batches.put(batch, entry)


def stand_in_history(ctx, event, target):
    history = ctx.store.messages_before(event, 8)
    attachments = TimelineAttachments(ctx.store, events=history)
    audience = ctx.store.places.require(target).audience_level

    def visible(previous):
        if not previous.place or previous.place.kind != "direct" or previous.seen_from != "owner":
            return False
        labels = event_labels(ctx.store, previous, attachments=attachments)
        return all(not (rule := ctx.gate.rule_for(label)).never and rule.min_level <= audience for label in labels)

    return followup.message_context(previous for previous in history if visible(previous))


async def route(ctx, batch, events, cfg, *, place=None, person=None):
    if superseded(ctx, batch.id):
        return
    event = events[-1]
    assistant_direct = next((item for item in reversed(events)
                             if is_inbound_assistant_direct(item) and not item.passive_system), None)
    voice = is_voice_turn(event)
    internal = event.kind != "message"
    target = internal_target(ctx, event) if internal else None
    # 本人私聊和内部事务归主任；群聊与外部会话按场所固定分到同一条主任分道。
    director = ctx.nodes.director() if internal else ctx.nodes.director_for(batch.place_key)
    if target == "core":
        handler = ctx.core_handlers.get((event.payload or {}).get("type"))
        if handler:
            summary = internal_summary(ctx, event, "core")
            batch.tags.route = Route(action="record_only", reason=summary)
            record_internal_route(ctx, batch, event, cfg)
            await handler(event)
            batch.status, batch.stage = "done", "B4"
            ctx.store.batches.put(batch)
            return
        target = "director"
    target = director.id if target == "director" else target
    if internal and target and ctx.store.nodes.get(target) is None:
        target = director.id
    unjudged = not internal and load(ctx, f"unjudged:{batch.id}", False)
    owner_bypass = not internal and load(ctx, f"owner_judge_bypass:{batch.id}", False)
    if not internal:
        if place is None:
            place = ctx.store.places.get(batch.place_key)
        if person is None and batch.tags.person.person_id:
            person = ctx.store.persons.get(batch.tags.person.person_id)
    paired_card = (paired_chime_in_card(ctx, batch.place_key, event)
                   if not internal and place and place.kind == "group" else None)
    if not unjudged:
        if owner_bypass:
            reason = ("本人对助手说的话交主任" if batch.tags.from_owner and batch.tags.to_assistant
                      else OWNER_BYPASS_REASON)
            batch.tags.route = Route(action="director", node_id=director.id, reason=reason)
        else:
            followup_handled, followup_reason = False, None
            owner_mirror = event.seen_from == "owner" and not batch.tags.from_owner and not batch.tags.to_assistant
            if not internal and owner_mirror:
                suggested = {name for name, score in (batch.tags.actions or {}).items()
                             if score.suggested and name != LOOK}
                immediate_actions = suggested - {"follow_up"}
                if not immediate_actions:
                    fu = followup.get(ctx, batch.id) or followup.linked(ctx, batch.id)
                    if "follow_up" in suggested or fu is not None:
                        followup_handled = True
                        if fu is not None and fu.status == "replied" and fu.stop_reason == "owner_replied":
                            followup_reason = FOLLOWUP_OWNER_REPLIED
                        elif fu is not None and fu.status == "waiting":
                            followup_reason = FOLLOWUP_WAITING
                        else:
                            followup_reason = FOLLOWUP_ONLY_RECORD
            batch.tags.route = choose_route(batch.tags, cfg.routing, director.id,
                internal=internal, internal_to=target, place=place, person=person, last_event=assistant_direct or event,
                followup_handled=followup_handled, followup_reason=followup_reason)
    elif group_route := group_mention_route(batch.tags, cfg.routing, director.id, place, person, unjudged=True):
        batch.tags.route = group_route
    selected = batch.tags.route
    existing = ctx.store.deliveries.list(trace_id=batch.id)
    reply_group = batch.place_key
    takeover = None
    if existing:
        if existing[0].tags:
            selected = batch.tags.route = existing[0].tags.route
        reply_group = existing[0].reply_place
    elif not internal:
        selected, reply_group = await behavior_route(ctx, batch, events, cfg, selected, director,
                                                     place, person, paired_card)
        if superseded(ctx, batch.id):
            return
        if (cfg.routing.stand_in.enabled and not batch.tags.from_owner and not voice
                and event.seen_from == "owner" and event.place and event.place.kind == "direct"
                and not ctx.switchboard.is_backfill(batch) and not selected.reason_code):
            takeover = stand_in.candidate(ctx, event, person, immediate=True, matter=batch.tags.matter)
            if takeover:
                reply_group = takeover["target_place"]
                node = stand_in.target_node(ctx, reply_group, batch.tags)
                selected = Route(action="director" if node.kind == "director" else "direct", node_id=node.id,
                                 reason="本人暂不可用，交助手私聊判断代接", reason_code="stand_in")
        batch.tags.route = selected
    detail = routing_detail(ctx, batch, event, cfg, group_rule=GROUP_RULES.get(selected.reason))
    if internal:
        selected.reason = internal_summary(ctx, event, selected.node_id)
        record_internal_route(ctx, batch, event, cfg, selected.node_id)
    if selected.action == "record_only":
        batch.status, batch.stage = "done", "B4"
        save_batch_result(ctx, batch, ctx.entry(batch.id, "B4", "route", selected.reason,
            config_version=batch.config_version, detail=detail.model_dump(mode="json")))
        return
    if (not internal and not voice and selected.reason_code not in ("group_chime_in", "stand_in")
            and (not unjudged or cfg.routing.quick_ack_delay_s > 0)):
        await quick_ack(ctx, batch, cfg)
        if superseded(ctx, batch.id):
            return
    confirmation = selected.reason == GROUP_CONFIRMATION
    internal_reply = (event.payload or {}).get("reply_place") if internal else None
    reply_place = (
        internal_reply
        if internal and isinstance(internal_reply, str) and internal_reply.startswith("comms:")
        else None if internal or confirmation else reply_group
    )
    facts = ({"reply_instruction": "这是对方发给助手账号的私聊，请在原会话答复，闲聊和简短问候也正常回。"}
             if assistant_direct else None)
    if voice:
        facts = {"reply_instruction": VOICE_INSTRUCTION}
    if takeover:
        facts = {"stand_in": takeover, "recent_messages": stand_in_history(ctx, event, reply_place)}
        expect = "note"
    elif internal:
        expect = (event.payload or {}).get("expect", "note")
    elif confirmation:
        expect = "task"
    elif (selected.reason_code in ("group_chime_in", "emotion_retort")
          or (not batch.tags.to_assistant and not assistant_direct and not owner_bypass and not voice)):
        # Keep passive chimes outside the realtime replacement rule for reply deliveries.
        expect = "note"
    else:
        expect = "reply"
    delivery = existing[0] if existing else Delivery(id=new_id("dlv"), trace_id=batch.id,
        node_id=selected.node_id, events=events, tags=batch.tags,
        expect=expect,
        reply_place=reply_place, facts=facts)
    with ctx.store.transaction():
        if not existing and not internal:
            delivery = ctx.runtime.attach_prior_reply(batch, delivery, event)
        ctx.store.deliveries.put(delivery)
        if takeover:
            stand_in.remember(ctx, takeover)
            followup.link_stand_in(ctx, batch, delivery)
    entry = None if internal else ctx.entry(batch.id, "B4", "route", selected.reason,
        refs={"node_id": selected.node_id, "dlv_id": delivery.id}, config_version=batch.config_version,
        detail=detail.model_dump(mode="json"))
    await dispatch_delivery(ctx, batch, delivery, entry)
