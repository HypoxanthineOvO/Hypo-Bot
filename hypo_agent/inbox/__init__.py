import json

from fastapi import APIRouter, Depends
from hypo_agent.schema import *
from hypo_agent.realtime import note_arrival
from hypo_agent.core.auth import channel_auth
from hypo_agent.voice_turn import VOICE_DEDUP_PREFIX, VOICE_PLACE_PREFIX, is_voice_turn
from .attachments import fingerprint, saved_fingerprint, remember, register_content
from .members import Membership
from .articles import ArticleCapture
from .details import accept_detail, record_duplicate
from .group_onboarding import queue_group_checkins
from .friend_requests import register as register_friend_requests
from .media import STICKER_ATTACHMENT
from .paired_places import (
    event_place, first_owner_reply, log_owner_already_replied, owner_reply_for_delivery,
    paired_owner_place, same_conversation, try_pair_group_event,
)


class Inbox(Membership):
    def __init__(self, ctx):
        self.ctx = ctx
        self.articles = ArticleCapture(ctx)

    async def stop(self):
        await self.articles.stop()

    event_place = staticmethod(event_place)

    def paired_owner_place(self, place):
        return paired_owner_place(self.ctx, place)

    def same_conversation(self, place, other):
        return same_conversation(self.ctx, place, other)

    def first_owner_reply(self, question_id, any_reply, related_ids=()):
        return first_owner_reply(self.ctx, question_id, any_reply, related_ids)

    def owner_reply_for_delivery(self, delivery, source_refs=()):
        return owner_reply_for_delivery(self.ctx, delivery, source_refs)

    def log_owner_already_replied(self, trace_id, reply, **refs):
        log_owner_already_replied(self.ctx, trace_id, reply, **refs)

    async def accept(self, channel_id, events):
        channel = next((c for c in self.ctx.config.current.channels.channels
                        if c.id == channel_id and c.enabled), None)
        if channel is None and channel_id != "console":
            raise AgentError("not_found", "渠道不存在或未启用")
        result = []
        for raw in events:
            if not raw.dedup_key.startswith(channel_id + ":"):
                raise AgentError("forbidden", "只能提交本渠道的事件编号")
            if channel_id == "console" and (raw.place.id.startswith(VOICE_PLACE_PREFIX)
                                            or raw.dedup_key.startswith(VOICE_DEDUP_PREFIX)):
                raise AgentError("forbidden", "语音消息须通过语音接口提交")
            if channel and raw.seen_from != channel.seen_from:
                raise AgentError("invalid_request", "消息来源与渠道登记不一致")
        # 整次确认只在所有消息都落盘后返回，失败时整批回滚。
        notices = []
        comms = getattr(self.ctx, "comms", None)
        settled, fresh, replaced = set(), set(), set()
        if not self.ctx.store.depth:
            await self.ctx.store.wait_for_write_idle()
        with self.ctx.store.transaction():
            result = await self.accept_messages(channel_id, events, notices, comms, settled, fresh, replaced)
            await queue_group_checkins(self, result)
        if replaced:
            self.ctx.switchboard.cancel_superseded(replaced)
            self.ctx.runtime.wake_superseded()
        for raw, event in zip(events, result):
            if event.id not in fresh:
                continue
            fresh.remove(event.id)
            self.articles.schedule(channel, event)
            paths = {part.path for part in raw.content
                     if part.type == "image" and part.text == STICKER_ATTACHMENT and part.path}
            refs = self.ctx.store.files.list(origin=event.id, limit=None) if paths else ()
            await self.ctx.behavior.received(event, (ref.id for ref in refs if ref.path in paths))
        for inquiry_id in settled:
            comms.after_settle(inquiry_id)
        for ask_id in notices:
            try:
                await self.ctx.gate.send_ask_notice(ask_id)
            except Exception:
                self.ctx.log("system", "A3", "error", "新成员请示已登记，通知稍后补发",
                             outcome="failed", refs={"ask_id": ask_id})
        return result

    async def accept_voice_turn(self, text: str, request_id: str, device_id: str,
                                conversation_hint: str | None) -> Event:
        ctx = self.ctx
        dedup_key = VOICE_DEDUP_PREFIX + request_id
        await ctx.store.wait_for_write_idle()
        with ctx.store.transaction():
            old = ctx.store.events.list(dedup_key=dedup_key, limit=1)
            if old:
                if not is_voice_turn(old[0]):
                    raise AgentError("duplicate", "语音请求编号已被占用")
                record_duplicate(ctx, old[0])
                return old[0]
            owner = ctx.owner()
            raw = RawEvent(dedup_key=dedup_key, occurred_at=ctx.now(), seen_from="assistant",
                from_self=False, place=Place(id=VOICE_PLACE_PREFIX + device_id, kind="direct", title="语音"),
                sender=Sender(account="console-owner", display_name=owner.name),
                content=[Content(type="text", text=text)])
            event = self.new_event("console", raw,
                payload={"type": "voice_turn", "request_id": request_id})
            self.observe_place(event)
            # Voice API turns have fixed per-request boundaries, so they never enter realtime merging.
            self.save(event)
            if conversation_hint is not None:
                ctx.store.db.execute("INSERT INTO meta VALUES(?,?)",
                                     (f"voice_hint:{event.id}", json.dumps(conversation_hint, ensure_ascii=False)))
            batch = ctx.store.batches.require(event.bat_id)
            ctx.log(batch.id, "H1", "accept", "收到本人语音请求", evt_id=event.id, refs={"person_id": owner.id})
        await ctx.behavior.received(event)
        await ctx.switchboard.process(batch)
        return event

    def arrival_order(self, events):
        """断线补收一次推来的积压先按原发时间排好再入批；没有积压时保持原顺序。"""
        cfg = self.ctx.config.current.routing.backfill
        now = self.ctx.now()
        late = cfg.enabled and any((now - raw.occurred_at).total_seconds() > cfg.lag_s for raw in events)
        indexed = list(enumerate(events))
        return sorted(indexed, key=lambda pair: (pair[1].occurred_at, pair[0])) if late else indexed

    async def accept_messages(self, channel_id, events, notices, comms, settled, fresh, replaced):
        accepted = {}
        for index, raw in self.arrival_order(events):
            accepted[index] = await self.accept_one(channel_id, raw, notices, comms, settled, fresh, replaced)
        return [accepted[i] for i in range(len(events))]

    async def accept_one(self, channel_id, raw, notices, comms, settled, fresh, replaced):
        old = self.ctx.store.events.list(dedup_key=raw.dedup_key)
        if old:
            previous = old[0]
            stored = saved_fingerprint(self.ctx, previous.id)
            if stored is None:
                fields = {key: getattr(previous, key) for key in RawEvent.model_fields}
                stored = fingerprint(RawEvent(**fields))
            plain_fingerprint = (fingerprint(raw.model_copy(update={"mentions_assistant": False}))
                                 if raw.mentions_assistant and raw.place.kind == "group" else None)
            mention_upgrade = (channel_id == previous.channel_id and raw.kind == "message"
                               and raw.seen_from == "assistant" and not raw.from_self
                               and previous.disposition == "accepted"
                               and plain_fingerprint is not None
                               and not previous.addressed_to_assistant and stored == plain_fingerprint)
            if mention_upgrade:
                previous.enrich.mentions_assistant = True
                self.ctx.store.events.put(previous, self.ctx.entry(previous.bat_id, "A3", "accept",
                    "补记明确点名", evt_id=previous.id, detail={"mentions_assistant": True}))
                self.ctx.switchboard.upgrade_mention(previous)
                try_pair_group_event(self.ctx, previous)
                if comms and (inquiry_id := comms.observe_inbound(previous)):
                    settled.add(inquiry_id)
                return previous
            repeated_upgrade = previous.enrich.mentions_assistant and stored == plain_fingerprint
            if (stored != fingerprint(raw) and not repeated_upgrade) or previous.channel_id != channel_id:
                raise AgentError("duplicate", "同一事件编号的内容不一致")
            record_duplicate(self.ctx, previous)
            return previous
        event = self.new_event(channel_id, raw)
        if event.kind == "member_joined":
            return await self.member_joined(event, notices)
        self.observe_place(event)
        # 双号回显单独落入已结束的审计批次，不影响同群待处理消息。
        if event.seen_from == "owner" and event.metadata.get("from_assistant") is True:
            event.disposition = "ignored"
            return self.save(event)
        if event.seen_from == "assistant" and event.from_self:
            event.disposition = "ignored"
        event = self.save(event)
        if prior_id := note_arrival(self.ctx, event, self.ctx.store.batches.require(event.bat_id)):
            replaced.add(prior_id)
        fresh.add(event.id)
        try_pair_group_event(self.ctx, event)
        if comms and (inquiry_id := comms.observe_inbound(event)):
            settled.add(inquiry_id)
        return event

    def new_event(self, channel_id, raw, *, payload=None):
        event_id = new_id("evt")
        content = register_content(self.ctx, channel_id, event_id, raw.content)
        event = Event(id=event_id, kind=raw.kind, channel_id=channel_id,
                      received_at=self.ctx.now(), bat_id="pending", content=content,
                      passive_system=raw.passive_system, payload=payload,
                      **raw.model_dump(exclude={"content", "kind", "passive_system"}))
        remember(self.ctx, event_id, raw)
        return event

    def save(self, event):
        with self.ctx.store.transaction():
            batch = self.ctx.switchboard.assign(event)
            event.bat_id = batch.id
            summary = "收到消息" if event.kind == "message" else "收到内部事件"
            entry = self.ctx.entry(batch.id, "A3", "accept", summary, detail=accept_detail(self.ctx, event),
                evt_id=event.id, outcome="skipped" if event.disposition == "ignored" else "ok")
            self.ctx.store.events.put(event, entry)
            self.ctx.store.batches.put(batch, self.ctx.entry(batch.id, "B5", "batch",
                "归入批次" if batch.status == "open" else "批次关闭",
                detail=self.ctx.switchboard.batch_detail(batch)))
        return event

    async def internal(self, kind, dedup_key, payload):
        if not isinstance(payload, dict) or not {"to", "type"} <= payload.keys():
            raise AgentError("invalid_request", "内部事件必须注明接收方和事件类型")
        with self.ctx.store.transaction():
            old = self.ctx.store.events.list(dedup_key=dedup_key)
            if old:
                if old[0].kind != kind or old[0].payload != payload:
                    raise AgentError("duplicate", "同一内部事件编号的内容不一致")
                record_duplicate(self.ctx, old[0])
                return old[0]
            return self.save(Event(id=new_id("evt"), kind=kind, dedup_key=dedup_key,
                occurred_at=self.ctx.now(), received_at=self.ctx.now(), payload=payload, bat_id="pending"))

    def register(self, app):
        router = APIRouter(dependencies=[Depends(channel_auth(self.ctx))])

        @router.post("/v1/channels/{channel_id}/events", response_model=EventsResponse)
        async def events(channel_id: str, body: EventsRequest):
            accepted = await self.accept(channel_id, body.events)
            return EventsResponse(accepted=[e.dedup_key for e in accepted])

        app.include_router(router)
        register_friend_requests(self.ctx, app)


def build(ctx):
    inbox = Inbox(ctx)
    ctx.ask_hooks.append(inbox.on_member_answer)
    return inbox
