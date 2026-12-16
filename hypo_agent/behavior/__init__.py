"""Behavior hooks connected to the application's inbox, routes, prompts and receipts."""
import asyncio
import json
import logging

from .host import BehaviorHost
from .models import Fragment, HookMeta, MessageView, PluginSpec, RenderView, RouteView, RouteVote, SentView
from .plugins import APOLOGY, THANKS, ChimeIn, EmotionDemo, EmotionSettings, PeerQuota, Stickers, decayed

PENDING = "behavior:receipt:pending:"
OBSERVED = "behavior:receipt:observed:"


class Builtins(BehaviorHost):
    def __init__(self, ctx):
        self.ctx = ctx
        self.receipt_lock = asyncio.Lock()
        super().__init__(self.journal, self.feature, (
            Stickers(self.collect, self.consider_sticker),
            ChimeIn(), PeerQuota(self.quota_remaining),
            EmotionDemo(self.track_mood, self.mood),
        ))

    def meta(self, trace_id, place_key, *, config_version=None, evt_id=None, bat_id=None, dlv_id=None, snd_id=None,
             conversation_key=None):
        return HookMeta(trace_id=trace_id, conversation_key=conversation_key or place_key,
                        config_version=config_version or self.ctx.config.version, at=self.ctx.now(),
                        evt_id=evt_id, bat_id=bat_id, dlv_id=dlv_id, snd_id=snd_id)

    def feature(self, plugin_id, version):
        value = getattr(self.ctx.config.at(version).features, plugin_id)
        if plugin_id == "emotion_demo":
            if value is False:
                return None
            settings = EmotionSettings.model_validate(value)
            return settings if settings.enabled else None
        if type(value) is not bool:
            raise ValueError("invalid behavior switch")
        return True if value else None

    def enabled(self, plugin_id, version=None):
        try:
            return self.feature(plugin_id, version or self.ctx.config.version) is not None
        except ValueError:
            return False

    def journal(self, meta, detail, failed):
        self.ctx.log(meta.trace_id, "behavior", "error" if failed else "lookup",
                     "互动插件调用失败" if failed else "互动插件决策",
                     outcome="failed" if failed else "ok", detail=detail,
                     refs={"dlv_id": meta.dlv_id, "snd_id": meta.snd_id},
                     evt_id=meta.evt_id, config_version=meta.config_version)

    def message(self, event, *, media=(), conversation_key=None, config_version=None):
        place_key = f"{event.channel_id}:{event.place.id}"
        person, owner, addressed = self.ctx.switchboard.identify(event)
        requester = (f"person:{person.id}" if person else
                     f"{event.channel_id}:{event.sender.account}" if event.sender and event.sender.account else None)
        cfg = self.ctx.config.at(config_version or self.ctx.config.version)
        lag = (event.received_at - event.occurred_at).total_seconds()
        return MessageView(meta=self.meta(event.bat_id, place_key, evt_id=event.id, bat_id=event.bat_id,
                                         conversation_key=conversation_key, config_version=config_version),
                           event_id=event.id, logical_message_id=event.id, channel_id=event.channel_id,
                           place_key=place_key, place_kind=event.place.kind, requester_key=requester,
                           is_owner=owner, addressed=addressed, from_self=bool(event.from_self and not owner),
                           passive=event.passive_system, backfill=cfg.routing.backfill.enabled and lag > cfg.routing.backfill.lag_s,
                           occurred_at=event.occurred_at, received_at=event.received_at, media=tuple(media),
                           visible_text="\n".join(part.text or "" for part in event.content if part.type == "text")[:2048])

    async def received(self, event, media=()):
        if event.kind == "message" and event.place:
            batch = self.ctx.store.batches.get(event.bat_id)
            place = f"{event.channel_id}:{event.place.id}"
            await self.on_message_received(self.message(event, media=media,
                config_version=batch.config_version if batch else None,
                conversation_key=self.ctx.switchboard.behavior_conversation(place)))

    async def collect(self, event_id, media):
        event = self.ctx.store.events.require(event_id)
        refs = [self.ctx.store.files.require(file_id) for file_id in media]
        self.ctx.stickers.schedule_capture(event, refs)

    def formal(self, place_key, person, *, receipt=None):
        try:
            return self.ctx.switchboard.behavior_formal(person) or bool(place_key and self.ctx.stickers.formal(place_key))
        except Exception as exc:
            if receipt:
                self.effect("stickers", "after_message_sent", receipt, "fault", "settings_unavailable")
            logging.getLogger(__name__).warning("无法判断会话正式程度，按正式会话处理（%s）", type(exc).__name__)
            return True

    def protections(self, events, tags, cfg):
        reasons = []
        if any(self.ctx.switchboard.identify(event)[1] for event in events):
            reasons.append("owner")
        if tags and (tags.matter.urgent >= cfg.routing.needs_action_threshold
                     or (tags.matter.needs_action >= cfg.routing.needs_action_threshold
                         and tags.matter.category in ("task", "booking", "question"))
                     or tags.mention_intent == "serious"):
            reasons.append("serious_work")
        return tuple(reasons)

    def render_view(self, node, delivery):
        event = next((item for item in reversed(delivery.events) if item.kind == "message" and item.place), None)
        meta = self.delivery_meta(delivery)
        person = self.ctx.store.persons.get(delivery.tags.person.person_id) if delivery.tags and delivery.tags.person.person_id else None
        return RenderView(meta=meta, node_kind=node.kind, expect=delivery.expect,
                          reply_place=delivery.reply_place,
                          requester_key=self.message(event).requester_key if event else None,
                          formal=self.formal(delivery.reply_place, person),
                          exempt_reasons=self.protections((event,), delivery.tags, self.ctx.config.at(meta.config_version)) if event else (),
                          route_reason_code=delivery.tags.route.reason_code if delivery.tags else None)

    def delivery_meta(self, delivery):
        batch = self.ctx.store.batches.get(delivery.trace_id)
        place = delivery.reply_place or (batch.place_key if batch else "")
        return self.meta(delivery.trace_id, place, config_version=batch.config_version if batch else None,
                         bat_id=batch.id if batch else None, dlv_id=delivery.id,
                         conversation_key=self.ctx.switchboard.behavior_conversation(place))

    def quota_remaining(self, view):
        return self.ctx.runtime.peer_image_remaining(view.meta.dlv_id)

    def mood_key(self, view, requester):
        return f"behavior:mood:{view.meta.conversation_key}:{requester}"

    def read_mood(self, key, at):
        row = self.ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        state = json.loads(row[0]) if row else {}
        score = decayed(state.get("score", 0), state.get("updated_at"), at)
        return state, score

    def mood(self, view):
        _, score = self.read_mood(self.mood_key(view, view.requester_key), view.meta.at)
        return score, "cold" if score <= -2 else "warm" if score >= 1.5 else "neutral"

    def track_mood(self, view, message):
        key = self.mood_key(view, message.requester_key)
        with self.ctx.store.transaction():
            state, score = self.read_mood(key, message.received_at)
            streak = state.get("streak", 0) if score <= -1 else 0
            if state.get("event") == message.logical_message_id:
                return score, streak, state.get("reason")
            if state.get("updated_at") and message.received_at.isoformat() < state["updated_at"]:
                return score, 0, None
            if APOLOGY.search(message.visible_text):
                score, streak, reason = max(0, score) + 1, 0, "emotion_apology"
            elif "serious_work" in view.exempt_reasons or THANKS.search(message.visible_text):
                score, streak, reason = max(0, score) + 1, 0, "emotion_recovered"
            elif view.intent == "troll_or_inject":
                streak += 1
                score -= 2 if streak >= 2 else 1.5
                reason = "emotion_provoked"
            else:
                return score, streak, None
            score = max(-3, min(3, score))
            self.ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, json.dumps({
                "score": score, "streak": streak, "updated_at": message.received_at.isoformat(),
                "event": message.logical_message_id, "reason": reason,
            })))
            return score, streak, reason

    def queue_sent(self, request, route, phase, *, receipt_key=None, channel_message_id=None, parts=None):
        try:
            self._queue_sent(request, route, phase, receipt_key, channel_message_id, parts)
        except Exception as exc:
            self.effect("host", "after_message_sent", self.meta(request.trace_id, route, snd_id=request.id),
                        "fault", type(exc).__name__)

    def _queue_sent(self, request, route, phase, receipt_key, channel_message_id, parts):
        delivery = self.ctx.store.deliveries.get(request.dlv_id) if request.dlv_id else None
        batch = self.ctx.store.batches.get(request.trace_id)
        tags = delivery.tags if delivery else None
        role = ("ack" if request.id.startswith("snd_ack_") else "notify" if request.kind == "notify_owner"
                else "chime_in" if tags and tags.route.reason_code == "group_chime_in" else "reply")
        receipt_key = receipt_key or request.id
        meta = self.meta(request.trace_id, route, snd_id=request.id, dlv_id=request.dlv_id,
                         config_version=batch.config_version if batch else None, bat_id=batch.id if batch else None,
                         conversation_key=self.ctx.switchboard.behavior_conversation(route))
        person = self.ctx.store.persons.get(tags.person.person_id) if tags and tags.person.person_id else None
        events = [event for event in delivery.events if event.kind == "message"] if delivery else []
        view = SentView(meta=meta, receipt_key=receipt_key, snd_id=request.id, effective_route=route,
                        channel_message_id=channel_message_id or request.channel_message_id,
                        confirmed_at=meta.at, transport=route.partition(":")[0] if route.startswith(("comms:", "console:")) else "adapter",
                        send_role=role, parts=parts if parts is not None else tuple(part.type for part in request.content),
                        confirmation_source=phase, formal=self.formal(route, person, receipt=meta),
                        exempt_reasons=self.protections(events, tags, self.ctx.config.at(meta.config_version)),
                        lightweight=bool(delivery and (delivery.facts or {}).get("lightweight_reply")))
        inserted = self.ctx.store.db.execute(
            "INSERT OR IGNORE INTO meta SELECT ?, ? WHERE NOT EXISTS (SELECT 1 FROM meta WHERE key=?)",
            (PENDING + receipt_key, view.model_dump_json(), OBSERVED + receipt_key))
        if inserted.rowcount and request.status == "sent" and "sticker" in view.parts:
            self.ctx.stickers.confirmed(request, route, view.confirmed_at)

    def has_pending_receipt(self, trace_id):
        return self.ctx.store.db.execute("""
            SELECT 1 FROM meta WHERE key GLOB ?
              AND CASE WHEN json_valid(value) THEN json_extract(value, '$.meta.trace_id') END = ?
            LIMIT 1""", (PENDING + "*", trace_id)).fetchone() is not None

    async def drain_sent(self):
        async with self.receipt_lock:
            rows = self.ctx.store.db.execute("SELECT key,value FROM meta WHERE key GLOB ?", (PENDING + "*",)).fetchall()
            for key, payload in rows:
                try:
                    view = SentView.model_validate_json(payload)
                except ValueError:
                    self.effect("host", "after_message_sent", self.meta("system", ""),
                                "fault", "invalid_receipt")
                    self.ctx.store.db.execute("DELETE FROM meta WHERE key=?", (key,))
                    continue
                await self.after_message_sent(view)
                with self.ctx.store.transaction():
                    self.ctx.store.db.execute("INSERT OR IGNORE INTO meta VALUES(?,?)", (OBSERVED + view.receipt_key, "1"))
                    self.ctx.store.db.execute("DELETE FROM meta WHERE key=?", (key,))

    def consider_sticker(self, view):
        if view.transport == "adapter" and view.send_role in ("reply", "chime_in"):
            request = self.ctx.store.sends.require(view.snd_id)
            self.ctx.stickers.queue_auto(request, view.effective_route)


def build(ctx):
    return Builtins(ctx)
