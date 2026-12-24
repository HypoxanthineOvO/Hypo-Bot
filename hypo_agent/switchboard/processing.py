import asyncio
from collections import Counter
from hypo_agent.realtime import merged_event_ids, superseded
from hypo_agent.gate.display import chat_error_reason, clean_chat_text
from hypo_agent.inbox.paired_places import find_counterpart_group_event, save_paired_places
from hypo_agent.shared.paired_places import opaque_place_title
from hypo_agent.schema import AgentError, Route
from hypo_agent.store.timeline import event_place
from .state import complete, empty_tags, identify, load, save, stage_after
from .judge_wait import retry_judge, unavailable
from .tagging import can_judge_voice, recognize, matter, ownership, folded_batch, passive_system_batch, UNAVAILABLE
from .transcribe import transcribe
from .sending import fixed_send
from .failover import FAILOVER_ATTENTION
from .routing import PAIRED_MESSAGE_DUPLICATE, PAIRED_MENTION_DUPLICATE, fast_route, route
from .unjudged import mark_unjudged
from hypo_agent import followup
from hypo_agent.voice_turn import is_voice_turn, save_batch_result


async def pipeline(ctx, batch):
    if superseded(ctx, batch.id) or not stage_after(batch, "B4"):
        return
    cfg = ctx.config.at(batch.config_version)
    events = ctx.store.events.require_many(merged_event_ids(ctx, batch))
    # 合并或恢复的批次仍按条排除助手回显。
    events = [event for event in events if event.disposition != "ignored"
              and not (event.seen_from == "owner" and event.metadata.get("from_assistant") is True)]
    if not events:
        record_only(ctx, batch, "助手回显，仅记录", "assistant_echo")
        return
    if events[-1].kind != "message":
        batch.tags = empty_tags()
        await route(ctx, batch, events, cfg)
        return
    if len(events) == 1 and is_voice_turn(events[0]):
        if stage_after(batch, "B1"):
            recognize(ctx, batch, events)
        if stage_after(batch, "B2"):
            complete(ctx, batch, "B2", "本人语音直达主任，不需要额外判断", outcome="skipped")
        await route(ctx, batch, events, cfg)
        return
    if passive_system_batch(ctx, events):
        record_only(ctx, batch, "系统提示，仅记录不打扰", "passive_system")
        return
    if folded_batch(ctx, batch, events, cfg.judges):
        record_only(ctx, batch, "折叠，不判断", "folded")
        return
    duplicates = paired_duplicates(ctx, batch, events) if any(event.seen_from == "owner" for event in events) else {}
    if duplicates and len(duplicates) == len(events):
        reason = PAIRED_MENTION_DUPLICATE if events[-1].addressed_to_assistant else PAIRED_MESSAGE_DUPLICATE
        record_only(ctx, batch, reason, "paired_assistant", counterparts=duplicates)
        return
    if duplicates:
        events = [event for event in events if event.id not in duplicates]
    failover = getattr(ctx.switchboard, "failover", None)
    if failover is not None:
        suppressed, reason = await failover.should_suppress(batch, cfg, events=events)
        if suppressed:
            record_only(ctx, batch, reason, FAILOVER_ATTENTION)
            return
    if stage_after(batch, "A2"):
        await transcribe(ctx, batch, events, cfg)
        if superseded(ctx, batch.id):
            return
    if stage_after(batch, "B1"):
        failed_voice = [part for event in events if event.enrich.transcript
                        and event.enrich.transcript.status == "failed" and all(identify(ctx, event)[1:])
                        for part in event.content if part.type == "voice"]
        if failed_voice and not await can_judge_voice(ctx, cfg.judges, failed_voice):
            await fixed_send(ctx, batch, f"snd_asr_{batch.id}",
                             "这条语音没听清，请再说一遍或打字", "语音重说提示")
            batch.status = "done"
            ctx.store.batches.put(batch)
            return
        recognize(ctx, batch, events)
    if batch.stage == "B1" and await fast_route(ctx, batch, events, cfg):
        return
    # Share only this attempt's input. Retries and resumed stages reload it.
    questions = {}
    if stage_after(batch, "B2"):
        await matter(ctx, batch, events, cfg, questions=questions)
    if superseded(ctx, batch.id):
        return
    track_follow_up(ctx, batch, events, cfg)
    if stage_after(batch, "B3"):
        await ownership(ctx, batch, events, cfg, questions=questions)
    await route(ctx, batch, events, cfg)


def paired_duplicates(ctx, batch, events):
    key = f"paired_duplicates:{batch.id}"
    prior = load(ctx, key)
    if prior is not None:
        return prior
    from hypo_agent.shared.paired_places import paired_assistant_place
    already_paired = bool(paired_assistant_place(ctx, batch.place_key))
    duplicates = {}
    for event in events:
        if event.seen_from != "owner":
            continue
        # 已配对群只做镜像去重（不传播身份），未配对群仍要求已确认发送者才建立配对。
        counterpart = (
            find_counterpart_group_event(ctx, event, match_mention=False, require_verified_sender=False)
            if already_paired else find_counterpart_group_event(ctx, event)
        )
        if not counterpart:
            continue
        duplicates[event.id] = counterpart.id
        if not already_paired and event.addressed_to_assistant:
            save_paired_places(ctx.store, event_place(counterpart), batch.place_key)
    counts = Counter(duplicates.values())
    confirmed = {event_id: other_id for event_id, other_id in duplicates.items() if counts[other_id] == 1}
    with ctx.store.transaction():
        save(ctx, key, confirmed)
        if len(confirmed) < len(events):
            for event_id, counterpart_id in confirmed.items():
                ctx.log(batch.id, "B4", "lookup", "镜像消息已由助手渠道接收", outcome="skipped",
                        evt_id=event_id, detail={"reason": "paired_assistant", "counterpart_evt_id": counterpart_id})
    return confirmed


def record_only(ctx, batch, reason, attention, *, counterparts=None):
    batch.tags = batch.tags or empty_tags()
    batch.tags.route = Route(action="record_only", reason=reason)
    batch.status, batch.stage = "done", "B4"
    detail = {"attention": attention}
    if counterparts:
        detail["counterparts"] = counterparts
    ctx.store.batches.put(batch, ctx.entry(batch.id, "B4", "route", reason, outcome="skipped",
        detail=detail, config_version=batch.config_version))


def track_follow_up(ctx, batch, events, cfg):
    # 计时只是记录；出任何问题都不能挡住这批消息的分流。
    if not batch.tags:  # consider 自己区分判断器建议与有人找本人两种来源
        return
    try:
        followup.consider(ctx, batch, events, cfg)
    except Exception as exc:
        ctx.log(batch.id, "G1", "error", "没回就催计时没有建立", outcome="failed",
                detail={"type": type(exc).__name__}, config_version=batch.config_version)


def followup_owner_reply(ctx, trace_id):
    item = followup.get(ctx, trace_id) or followup.linked(ctx, trace_id)
    return followup.first_reply(ctx, item) if item else None


async def run_batch(ctx, batch):
    if batch.status == "waiting_judge" and (slots := getattr(ctx.judge, "recovery_slots", None)) is not None:
        async with slots:
            return await _run_batch(ctx, batch)
    await _run_batch(ctx, batch)


async def _run_batch(ctx, batch):
    cfg = ctx.config.at(batch.config_version)
    internal = ctx.store.events.require(batch.event_ids[-1]).kind != "message"
    while True:
        try:
            await pipeline(ctx, batch)
            return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if superseded(ctx, batch.id):
                return
            exc = error if isinstance(error, AgentError) else AgentError("internal", "总机处理失败", False)
            batch.last_error = exc.error
            stage = batch.stage or "A2"
            if not internal and stage in ("B1", "B2") and exc.error.code in UNAVAILABLE:
                if await retry_judge(ctx, batch, exc.error, cfg):
                    continue
                events = ctx.store.events.require_many(merged_event_ids(ctx, batch))
                if mark_unjudged(ctx, batch, events, cfg):
                    continue
                await unavailable(ctx, batch, exc.error, cfg, retried=True)
                return
            batch.attempts += 1
            failed_stage = "B4" if internal else {
                "A2": "B1", "B1": "B2", "B2": "B3", "B3": "B4"}.get(stage, "A2")
            key = f"attempts:{batch.id}:{failed_stage}"
            attempt = load(ctx, key, 0) + 1
            save(ctx, key, attempt)
            retry = exc.error.retryable and attempt <= cfg.runtime.retries
            batch.status = "closed" if retry else "failed"
            save_batch_result(ctx, batch, ctx.entry(batch.id, failed_stage, "error",
                "处理遇到暂时错误，稍后重试" if retry else "这批消息处理失败",
                outcome="failed", detail={"code": exc.error.code, "reason": chat_error_reason(
                    ctx, exc.error.message if isinstance(error, AgentError) else "", "处理超时或内部异常")},
                config_version=batch.config_version))
            if not retry:
                # 判断器格式不符、解析出错这类内部错误只记日志；本人自己发的话没处理成，才用一句人话请他再说一次。
                tags = batch.tags
                if tags and tags.from_owner:
                    place = ctx.store.places.get(batch.place_key)
                    place_label = (clean_chat_text(ctx, place.title)
                                   if place and not opaque_place_title(place.title, batch.place_key) else "")
                    where = f"在「{place_label}」" if place_label else ""
                    await ctx.gate.notify_owner("info", f"你刚才{where}说的话我没处理成，方便的话再发一次。",
                                                trace_id=batch.id)
                return
            await asyncio.sleep(exc.error.retry_after_s or cfg.runtime.retry_interval_s * 2 ** (attempt - 1))
