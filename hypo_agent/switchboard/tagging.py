from dataclasses import replace
import logging
import sqlite3

from hypo_agent.store.labels import TimelineAttachments, has_never_labels, late_file_refs
from hypo_agent.inbox.paired_places import merge_paired_history
from hypo_agent.shared.paired_places import opaque_place_title, paired_assistant_place, paired_owner_place
from hypo_agent.judge.actions import LOOK, action_scores
from hypo_agent.judge.background import chime_in_rules, confirmed_place_facts, read_batch_background, safe_brief
from hypo_agent.judge.inputs import (AttachmentContext, BatchJudgeContext, MEDIA_HISTORY_WINDOW, MessageContext,
    aware_timestamp, batch_fields, build_batch_questions, can_use_voice_input, effective_b2, elapsed, has_gemini_route,
    ownership_candidates, skip_folded)
from hypo_agent.schema import AgentError, Matter, OwnerNode
from .state import batch_tags, complete, identify, is_inbound_assistant_direct, load, save, text_of
from .mentions import mentions_owner
from .lookup_detail import lookup_detail
from .route_detail import ownership_detail
from .routing import can_chime_in, paired_chime_in_card


UNAVAILABLE = {"unavailable", "timeout", "rate_limited", "unauthorized", "forbidden"}


def passive_system_batch(ctx, events):
    for event in events:
        if event.kind != "message" or event.passive_system is not True or event.from_self:
            return False
        if is_inbound_assistant_direct(event):
            continue
        if event.mentions_owner or event.addressed_to_assistant or mentions_owner(event, ctx):
            return False
        _, from_owner, to_assistant = identify(ctx, event)
        if from_owner or to_assistant:
            return False
    return bool(events)


async def answers(ctx, batch, ids, inputs):
    cached = {id: load(ctx, f"judge:{batch.id}:{id}") for id in ids}
    if any(value is None for value in cached.values()):
        results = await ctx.judge.judge_many(ids, {**inputs, "_trace_id": batch.id,
            "_config_version": batch.config_version, "_silent_failure": batch.status == "waiting_judge"})
        # 旧的假判断器替身可能只返回原来的必答题。
        cached = {id: results[id].model_dump() for id in ids
                  if id in results or id not in ("mention_intent", "chime_in")}
        with ctx.store.transaction():
            for id, result in cached.items():
                save(ctx, f"judge:{batch.id}:{id}", result)
    return cached


def probability(result):
    choice, confidence = result["choice"], result["confidence"]
    if choice not in ("yes", "no", "是", "否"):
        raise AgentError("invalid_request", "辨事问题的答案不是是或否")
    return confidence if choice in ("yes", "是") else 1 - confidence


def _score_map(result: dict) -> dict[str, float]:
    return {
        item["option"]: float(item["p"])
        for item in (result.get("scores") or ())
        if isinstance(item, dict) and isinstance(item.get("option"), str)
        and isinstance(item.get("p"), (int, float))
    }


def _resolve_mention_intent(intent: dict | None, threshold: float, text: str) -> str | None:
    if not intent:
        return None
    if intent["confidence"] >= threshold:
        return intent["choice"]
    scores = _score_map(intent)
    positive = [(opt, scores[opt]) for opt in ("serious", "playful") if opt in scores]
    if positive and sum(p for _, p in positive) >= threshold:
        best = max(positive, key=lambda pair: pair[1])[0]
        if (best == "playful" and intent["choice"] == "playful"
                and scores.get("serious", 0) > scores.get("troll_or_inject", 0)
                and any(cue in text for cue in ("说错了", "搞错了", "这不对", "核实", "核对", "查证",
                                                "先停", "别动线上", "不要上线", "停止操作"))):
            return "serious"
        return best
    return None


def _resolve_chime_in(chime_in: dict | None, threshold: float) -> str | None:
    if not chime_in:
        return None
    scores = _score_map(chime_in)
    positive = [(opt, scores[opt]) for opt in ("help_or_fix", "tech_nudge", "praise_or_vibe") if opt in scores]
    if positive:
        if sum(p for _, p in positive) >= threshold:
            return max(positive, key=lambda pair: pair[1])[0]
        return "stay_silent" if scores.get("stay_silent", 0.0) >= threshold else None
    if chime_in["confidence"] >= threshold:
        return chime_in["choice"]
    return None


def recognize(ctx, batch, events):
    event = events[-1]
    batch.tags = batch_tags(ctx, batch, events)
    person = ctx.store.persons.get(batch.tags.person.person_id) if batch.tags.person.person_id else None
    detail = lookup_detail(ctx, batch, event, person)
    complete(ctx, batch, "B1", "认人结果" if person else "没有登记", detail=detail.model_dump(mode="json"))


def speaker_display(event, person):
    name = person.name if person else event.sender.display_name if event.sender else ""
    if event.sender and name.strip() == event.sender.account:
        return ""
    return safe_brief(name, (event.sender.account,) if event.sender else ())


def attachment_contexts(ctx, parts, refs=None, *, event=None):
    files = refs if refs is not None else ctx.store.files
    root = ctx.store.path / "files"
    entries = [(part.type, part.file_id, files.get(part.file_id) if part.file_id else None, False)
               for part in parts if part.file_id or part.type in ("image", "file", "voice")]
    if event is not None and refs is not None:
        entries.extend(("file", ref.id, ref, True) for ref in late_file_refs(ctx.store, event, attachments=refs))
    return tuple(AttachmentContext(kind, ref.name if ref else "", file_id,
                                   root / ref.path if ref else None, root, ref.mime if ref else "", late=late)
                 for kind, file_id, ref, late in entries if not ref or not has_never_labels(ctx.store, ref.labels))


async def can_judge_voice(ctx, judges, parts):
    # A fallback route alone cannot replace a failed transcription.
    if judges.implementation != "gemini_decisions":
        return False
    return await can_use_voice_input(attachment_contexts(ctx, parts), len(parts))


def event_message(ctx, event, accounts=(), refs=None):
    person, owner, _ = identify(ctx, event)
    # 识别仍使用原账号，但只把安全的显示名交给模型。
    name = speaker_display(event, person)
    attachments = attachment_contexts(ctx, event.content, refs, event=event)
    return MessageContext(text_of((event,)), safe_brief(name, accounts), owner, event.mentions_owner,
                          event.addressed_to_assistant, event.occurred_at, person.id if person else "", attachments,
                          sender_is_assistant=event.seen_from == "assistant" and bool(event.from_self))


def history_message(ctx, row, accounts, refs=None):
    if has_never_labels(ctx.store, row.labels):
        if row.send:
            topic = "请示" if row.ask_id else safe_brief(row.topic or "未标注", accounts)
            return MessageContext(f"[助手曾发出私密通知（主题：{topic}）]", at=row.at, sender_is_assistant=True)
        message = event_message(ctx, row.event, accounts)
        return replace(message, text="[含仅本人私密内容的消息]", sender_is_owner=row.role == "owner", attachments=())
    if row.role == "assistant" or row.event is None:
        message = MessageContext(row.text, at=row.at, sender_is_assistant=True)
        if refs is not None and row.event:
            message = replace(message, attachments=attachment_contexts(ctx, row.event.content, refs, event=row.event))
    else:
        message = event_message(ctx, row.event, accounts, refs)
        if row.role == "owner":
            message = replace(message, sender_is_owner=True)
    if refs is not None:
        attachments = message.attachments
        if row.send:
            attachments += attachment_contexts(ctx, row.send.content, refs)
        if row.mirror_event:
            attachments += attachment_contexts(ctx, row.mirror_event.content, refs, event=row.mirror_event)
        message = replace(message, attachments=attachments)
    return message


def ownership_plan(ctx, batch, cfg):
    return ownership_candidates(ctx.store.nodes.list(), batch.place_key, cfg.routing.candidate_limit)


def _place_status(ctx, place, history, now):
    from hypo_agent.shared.place_status import SEND_SCAN_LIMIT, active_tasks, waiting_followups_in

    def optional(name, query):
        try:
            return query()
        except (AttributeError, sqlite3.Error, TypeError, ValueError, RuntimeError, AgentError) as exc:
            logging.getLogger(__name__).warning("判断场所状态 %s 不可用（%s）", name, type(exc).__name__)
            return None

    places = {place, optional("paired_owner", lambda: paired_owner_place(ctx, place)),
              optional("paired_assistant", lambda: paired_assistant_place(ctx, place))} - {None}
    cutoff = aware_timestamp(now)

    def valid_times(times):
        for when in times:
            stamp = aware_timestamp(when)
            if stamp is not None and cutoff is not None and stamp <= cutoff:
                yield when

    status = {}
    waiting = []
    speech = [row.at for row in history if row.role == "assistant"]
    for key in places:
        items = optional("pending_followups", lambda: waiting_followups_in(ctx, key))
        waiting.extend(items or ())
        spoke = optional("assistant_last_spoke_ago", lambda: ctx.switchboard.last_spoke(key))
        speech.append(spoke)
        if key != place and not elapsed(spoke, now) and cutoff is not None:
            # Owner-side input may not include the assistant's timeline. Read only for the timestamp.
            rows = optional("paired_history", lambda: ctx.store.place_timeline_before(
                key, before_at=now, limit=ctx.config.current.judges.history_limit))
            speech.extend(row.at for row in rows or () if row.role == "assistant")
    if waiting:
        pending = {"count": len({item.id for item in waiting})}
        oldest = min(valid_times(item.started_at for item in waiting), key=aware_timestamp, default=None)
        if age := elapsed(oldest, now):
            pending["oldest_ago"] = age
        status["pending_followups"] = pending
    tasks = optional("active_tasks", lambda: active_tasks(
        ctx, lambda task, origin: origin in places, SEND_SCAN_LIMIT, places=places))
    if tasks:
        status["active_tasks"] = len({task.id for task, _ in tasks})

    latest = max(valid_times(speech), key=aware_timestamp, default=None)
    if age := elapsed(latest, now):
        status["assistant_last_spoke_ago"] = age
    return status


def read_judge_context(ctx, batch, events, cfg, *, evaluated_at=None, plan=None):
    judges = cfg.judges
    bound, candidates = plan if plan is not None else ownership_plan(ctx, batch, cfg)
    first, last = events[0], events[-1]
    addressed = batch.tags.to_assistant and not batch.tags.from_owner
    mention_intent = addressed and "mention_intent" in judges.questions
    stored = ctx.store.places.get(batch.place_key)
    place_kind = last.place.kind if last.place else stored.kind if stored else ""
    paired_card = paired_chime_in_card(ctx, batch.place_key, last) if place_kind == "group" else None
    chime_in = cfg.features.chime_in is True and "chime_in" in judges.questions and can_chime_in(
        batch.tags, stored, last, paired_assistant_card=paired_card)
    fields = batch_fields(judges, mention_intent=mention_intent, chime_in=chime_in)
    gemini = has_gemini_route(judges)
    history_since = last.occurred_at - MEDIA_HISTORY_WINDOW if "history" not in fields else None
    paired_owner = paired_owner_place(ctx, batch.place_key) if place_kind == "group" else None
    history = ctx.store.place_timeline_before(batch.place_key, anchor=first, exclude_bat_id=first.bat_id,
        after_at=history_since, limit=judges.history_limit) if "history" in fields or gemini else ()
    if paired_owner and ("history" in fields or gemini):
        owner_history = ctx.store.place_timeline_before(paired_owner, anchor=first, after_at=history_since,
            limit=judges.history_limit)
        history = merge_paired_history(ctx, events, history, owner_history, assistant_place=batch.place_key,
                                       enforce_labels=True)[-judges.history_limit:]
    history_events = (event for row in history for event in (row.event, row.mirror_event) if event)
    accounts = frozenset(ctx.store.account_names()) | {e.sender.account for e in (*events, *history_events) if e.sender}
    refs = TimelineAttachments(ctx.store, history, events=events) if gemini else None
    messages = tuple(event_message(ctx, event, accounts, refs) for event in events)
    place_title = last.place.title if last.place else stored.title if stored else ""
    if paired_owner and (opaque_place_title(place_title, batch.place_key)
                         or not safe_brief(place_title, accounts, limit=100)):
        owner_card = ctx.store.places.get(paired_owner)
        if owner_card and not opaque_place_title(owner_card.title, paired_owner):
            place_title = owner_card.title
        elif opaque_place_title(place_title, batch.place_key):
            place_title = ""
    evaluated_at = evaluated_at or ctx.now()
    background = read_batch_background(ctx.store, messages, batch.place_key, place_kind, first.occurred_at,
        last.occurred_at, extra_accounts=accounts, fallback_role=judges.place_roles.get(batch.place_key, ""),
        confirmed_facts=confirmed_place_facts(ctx, batch.place_key, first.occurred_at, accounts, at=evaluated_at)
        if place_kind == "group" else (), fallback_place_profile=paired_card.profile if paired_card else None,
        followup_cfg=cfg.routing.followup, freshness_at=evaluated_at, zone=ctx.timezone())
    folded = folded_batch(ctx, batch, events, judges, place=stored)
    decisions = ()
    if chime_in and not folded:
        cards = (stored, paired_card or (ctx.store.places.get(paired_owner) if paired_owner else None))
        decisions = chime_in_rules(ctx, cards, first.occurred_at, accounts)
    return BatchJudgeContext(text_of(events), messages, place_kind, safe_brief(place_title, accounts, limit=100),
        tuple(history_message(ctx, row, accounts, refs) for row in history), background, candidates, bound is not None,
        batch.tags.from_owner and batch.tags.to_assistant, last.occurred_at, evaluated_at, last.kind,
        accounts, folded, non_owner_to_assistant=addressed, chime_in_eligible=chime_in,
        timezone=cfg.runtime.timezone, chime_in_rules=decisions,
        place_status=_place_status(ctx, batch.place_key, history, evaluated_at)
        if gemini or judges.implementation == "decisions" else {})


async def matter(ctx, batch, events, cfg, *, questions=None):
    try:
        judges = cfg.judges
        owner_bypass = batch.tags.from_owner and (
            batch.tags.to_assistant or ctx.is_owner_place(batch.place_key)
        )
        if owner_bypass and not ctx.judge.available:
            cooldown_fn = getattr(ctx.judge, "cooldown_remaining", None)
            cooling_down = (
                judges.implementation == "fake"
                or (cooldown_fn(judges) > 0 if callable(cooldown_fn) else True)
            )
            if cooling_down:
                if not batch.tags.to_assistant:
                    with ctx.store.transaction():
                        save(ctx, f"owner_judge_bypass:{batch.id}", True)
                    complete(ctx, batch, "B2", "判断器全部不可用，本人私聊直通", outcome="skipped")
                else:
                    complete(ctx, batch, "B2", "判断器不可用", outcome="skipped")
                return False
        judge_ctx = read_judge_context(ctx, batch, events, cfg)
        plan = build_batch_questions(judge_ctx, judges)
        if questions is not None:
            questions["plan"] = plan
        if not plan.matter:
            untranscribed = any(e.enrich.transcript and e.enrich.transcript.status == "failed" for e in events)
            batch.tags.matter = Matter(category="untranscribed" if untranscribed else "unknown",
                about_owner=0, needs_action=0, urgent=0)
            complete(ctx, batch, "B2", "语音未转写，不判断内容" if untranscribed else "无文字可判断", outcome="skipped")
            return True
        results = await answers(ctx, batch, list(plan.matter.ids), plan.matter.inputs)
        if intent := results.get("mention_intent"):
            batch.tags.mention_intent = _resolve_mention_intent(
                intent, judges.questions["mention_intent"].threshold, text_of(events)
            )
        if chime_in := results.get("chime_in"):
            batch.tags.chime_in = _resolve_chime_in(
                chime_in, judges.questions["chime_in"].threshold
            )
        category = results["matter"]
        if category["choice"] not in cfg.judges.questions["matter"].options:
            raise AgentError("invalid_request", "辨事结果不在类别表里")
        keys = ("about_owner", "needs_action", "urgent")
        values = {field: probability(results[field]) for field in keys if field in results}
        if judges.apply_question_rules:
            values = effective_b2(category["choice"], {k: results[k]["choice"] for k in keys if k in results},
                                  values, plan.only_matter)
        if judges.action_judging:
            has_owner = any(m.sender_is_owner for m in judge_ctx.messages)
            has_other = any(not m.sender_is_owner for m in judge_ctx.messages)
            batch.tags.actions = action_scores(results, judges.action_thresholds, questions=judges.questions,
                has_owner=has_owner, has_other=has_other, speaker_guards=judges.action_speaker_guards)
            if judges.action_infers_needs_action and any(
                    score.suggested for action, score in batch.tags.actions.items() if action not in (LOOK, "follow_up")):
                values["needs_action"] = 1.0
        batch.tags.matter = Matter(category=category["choice"], **values)
    except AgentError as exc:
        if exc.error.code in UNAVAILABLE and batch.tags.from_owner and (
            batch.tags.to_assistant or ctx.is_owner_place(batch.place_key)
        ):
            if not batch.tags.to_assistant:
                with ctx.store.transaction():
                    save(ctx, f"owner_judge_bypass:{batch.id}", True)
                complete(ctx, batch, "B2", "判断器全部不可用，本人私聊直通")
            else:
                complete(ctx, batch, "B2")
            return False
        if not (batch.tags.from_owner and batch.tags.to_assistant):
            raise
        complete(ctx, batch, "B2")
        return False
    if batch.tags.actions:
        summary = ("助手建议的动作参与分流" if judges.action_infers_needs_action
                   else "助手建议的动作：只记录，未执行")
        complete(ctx, batch, "B2", summary, action="judge", detail={
            "kind": "action_suggestions",
            "actions": {k: v.model_dump(mode="json") for k, v in batch.tags.actions.items()},
        })
    else:
        complete(ctx, batch, "B2")
    return True


async def ownership(ctx, batch, events, cfg, *, questions=None):
    if (batch.tags.from_owner and batch.tags.to_assistant) or load(ctx, f"owner_judge_bypass:{batch.id}", False):
        complete(ctx, batch, "B3")
        return
    bound, candidates = ownership_plan(ctx, batch, cfg)
    plan = (questions or {}).get("plan")
    cached = load(ctx, f"judge:{batch.id}:owner_node") if candidates and not bound else None
    if plan is None and candidates and not bound and cached is None and not batch.tags.owner_node:
        inputs = read_judge_context(ctx, batch, events, cfg, plan=(bound, candidates))
        plan = build_batch_questions(inputs, cfg.judges)
    if plan is not None and not plan.matter:
        complete(ctx, batch, "B3")
        return
    summary = None
    if bound:
        batch.tags.owner_node = [OwnerNode(node_id=bound.id, confidence=1, by="binding")]
        summary = "场所绑定"
    else:
        if batch.tags.owner_node:
            summary = "沿用已有归属"
        elif candidates:
            # 恢复旧批时，沿用持久化答案；未合并的归属题使用同一个请求计划。
            if cached is not None:
                result = cached
            elif plan.ownership:
                result = (await ctx.judge.judge("owner_node", {**plan.ownership.inputs, "_trace_id": batch.id,
                    "_config_version": batch.config_version, "_silent_failure": batch.status == "waiting_judge"})).model_dump()
                save(ctx, f"judge:{batch.id}:owner_node", result)
            else:
                result = (await answers(ctx, batch, list(plan.matter.ids), plan.matter.inputs))["owner_node"]
            selected = next((n for n in candidates if n.id == result["choice"]), None)
            if selected:
                batch.tags.owner_node = [OwnerNode(node_id=selected.id,
                    confidence=result["confidence"], by="judge")]
            elif result["choice"] != "none":
                raise AgentError("invalid_request", "归属判断不在候选节点里")
        else:
            summary = "归属暂不明确"
    if batch.tags.owner_node and batch.tags.person.person_id:
        person = ctx.store.persons.require(batch.tags.person.person_id)
        if person.confirmed_by_owner:
            batch.tags.person.level = max([person.global_level] + [r.level for r in person.relations
                if r.node_id == batch.tags.owner_node[0].node_id])
    detail = ownership_detail(ctx, batch, cfg, bound=bound is not None)
    complete(ctx, batch, "B3", summary or "归属结果", action="route", detail=detail.model_dump(mode="json"))


def folded_batch(ctx, batch, events, judges, *, place=None):
    if not judges.skip_folded_places or is_inbound_assistant_direct(events[-1]):
        return False
    place = place or ctx.store.places.get(batch.place_key)
    if not place or place.attention != "folded":
        return False
    messages = tuple(MessageContext(text_of((event,)), sender_is_owner=identify(ctx, event)[1],
        mentions_owner=mentions_owner(event, ctx), mentions_assistant=event.addressed_to_assistant) for event in events)
    return skip_folded(judges, place, ctx.owner(), messages)
