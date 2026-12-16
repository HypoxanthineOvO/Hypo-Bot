"""本人通知、晚间汇总和演习模式。"""
import asyncio
from datetime import datetime, timedelta
import hashlib
import json
import logging
import re

import httpx

from hypo_agent.egress import EgressSealError, enforce_egress_seal
from hypo_agent.realtime import REPLACED_REASON, superseded
from hypo_agent.schema import *
from hypo_agent.switchboard.state import _direct_identify
from . import group_digest
from .capabilities import _is_all_owner_delivery, _is_internal_system_delivery
from .display import send_part_text
from .asks import _HARD_REDLINE_ASK_TEXT, _URGENT_NIGHT_ASK
from .policy import HARD_SECRET_BLOCK_REASON, OWNER_READONLY_BLOCK_REASON
from hypo_agent.shared.notices import fit_spoken, spoken_text, voice_brief
from .night_mode import evaluate_night_autonomous, is_night_voice_quiet

BLOCK_NOTICE_PREFIX = "snd_gate_block_"
_SECRET_NOTICE_CATEGORIES = {
    "pem_private_key": "私钥",
    "db_uri_credentials": "数据库连接凭据",
    "assigned_password_en": "密码或会话凭据",
    "assigned_password_zh": "密码或会话凭据",
    "unscannable_attachment": "附件无法检查",
    "unscannable_large_text_attachment": "附件无法检查",
}
OPS_ALERT_PREFIX = "snd_ops_alert_"
OPS_CONSOLE_ALERT_PREFIX = "snd_ops_alert_console_"
L2_PENDING_PREFIX = "voice_l2_pending:"
NIGHT_NOTIFY_PREFIX = "gate:night_notify:"
NIGHT_ROUTE_PREFIX = "gate:night_route:"
NIGHT_ARCHIVE_TOPIC = "夜间留档"
NIGHT_WORKER_TOPIC = "夜间自主"
ALARM_TOPICS = {"alarm", "闹钟", "叫醒"}
_LOG = logging.getLogger(__name__)


def is_alarm_request(request, cfg=None):
    topic = getattr(request.target, "topic", None)
    return bool(topic in ALARM_TOPICS or request.id.startswith("snd_alarm_")
                or (cfg and (topic in cfg.alarm_topics or request.id.startswith(tuple(cfg.alarm_prefixes)))))


def _enforce_voice_egress(endpoint):
    try:
        enforce_egress_seal(endpoint)
    except EgressSealError as exc:
        raise AgentError("forbidden", str(exc)) from exc


def home_transitions(ctx, since, now):
    """Yield archived sleep, wake and departure transitions in occurrence order, newest first."""
    rows = ctx.store.db.execute("""SELECT data FROM events
        WHERE json_extract(data, '$.channel_id') = 'ops'
        AND json_extract(data, '$.place.id') = 'home'
        AND julianday(json_extract(data, '$.occurred_at')) >= julianday(?)
        AND julianday(json_extract(data, '$.occurred_at')) <= julianday(?)
        AND julianday(coalesce(json_extract(data, '$.received_at'), json_extract(data, '$.occurred_at')))
            <= julianday(?)
        ORDER BY julianday(json_extract(data, '$.occurred_at')) DESC, rowid DESC""",
        (since.isoformat(), now.isoformat(), now.isoformat()))
    for (raw,) in rows:
        event = json.loads(raw)
        payload = event.get("payload") or {}
        for key in (event["dedup_key"], payload.get("dedup_key"), payload.get("home_transition")):
            if isinstance(key, str):
                transition = ":".join(key.removeprefix("ops:").split(":", 2)[:2])
                if transition in {"home:sleep_start", "home:wake_up", "home:left"}:
                    yield transition, datetime.fromisoformat(event["occurred_at"])
                    break


def owner_is_sleeping(ctx, now):
    latest = next(home_transitions(ctx, now - timedelta(hours=24), now), None)
    return latest is not None and latest[0] == "home:sleep_start"


def owner_activity_after(ctx, since, now):
    owner_channels = {channel.id for channel in ctx.config.current.channels.channels if channel.seen_from == "owner"}
    rows = ctx.store.db.execute("""SELECT data FROM events
        WHERE json_extract(data, '$.kind') = 'message'
        AND NOT coalesce(json_extract(data, '$.passive_system'), 0)
        AND julianday(json_extract(data, '$.occurred_at')) >= julianday(?)
        AND julianday(json_extract(data, '$.occurred_at')) <= julianday(?)
        ORDER BY julianday(json_extract(data, '$.occurred_at')) DESC, rowid DESC""",
        (since.isoformat(), now.isoformat()))
    for (data,) in rows:
        event = Event.model_validate_json(data)
        if (not since < event.occurred_at <= now or event.received_at > now or not event.channel_id
                or (event.seen_from == "assistant" and event.from_self)):
            continue
        if (event.from_self and (event.seen_from == "owner" or
                                (event.seen_from is None and event.channel_id in owner_channels))
                or _direct_identify(ctx, event)[1]):
            yield event


def _voice_text(ctx, request, is_alarm, max_chars):
    """Speak what the notification is actually about, adapted to the speaker's length budget."""
    written = "\n".join(("附件 " if part.type == "file" else "") + send_part_text(ctx, part)
                        for part in request.content if part.type in ("text", "file"))
    if is_ops_alert(request):
        prefix, body = "系统告警：", voice_brief(written)
    elif is_alarm or request.id.startswith("snd_alarm_"):
        prefix, body = "起床啦，", spoken_text(written)
        if not body:
            body = "到了约好的起床时间。" if request.target.topic in ALARM_TOPICS else "有急事需要你现在看一眼微信。"
    else:
        prefix, body = "提醒一下，", spoken_text(written)
    if not body:
        body = "有一条新通知，详情在微信里。"
    return fit_spoken(prefix + body, max_chars)


def is_ops_alert(request):
    return (request.from_node == "core" and request.id.startswith(OPS_ALERT_PREFIX)
            and isinstance(request.target, OwnerTarget) and request.target.owner_tier == "important")


class Notifications:
    def owner_reply_for_send(self, request):
        ctx = self.ctx
        if request.id.startswith(FOLLOWUP_SEND_PREFIX):
            return ctx.switchboard.followup_owner_reply(request.trace_id)
        if request.id.startswith("snd_notice_ask_"):
            ask = ctx.store.asks.get(request.id.removeprefix("snd_notice_"))
            return self.stale_reply_ask(ask) if ask else None
        if request.id.startswith("snd_digest_"):
            pin = self.meta_get("gate:digest_trigger:" + request.trace_id)
            if pin and pin["request_id"] == request.id:
                return next((reply for snd_id in pin["snd_ids"] if snd_id != request.id
                             and (item := ctx.store.sends.get(snd_id)) and item.status in ("blocked", "deferred")
                             and (reply := self.owner_reply_for_send(item))), None)
        if not request.dlv_id:
            return None
        delivery = ctx.store.deliveries.get(request.dlv_id)
        if not delivery:
            return None
        target = getattr(request.target, "place", None)
        if self.owner_target(request):
            # 部门转交保留原事件和成果标记，只有明确的后台回告才免检。
            facts = delivery.facts or {}
            if (facts.get("type") != "followup_due" and not facts.get("stand_in")
                    and (facts.get("type") == "worker_report"
                         or any(event.kind == "task_report" for event in delivery.events))):
                return None
        else:
            if request.kind not in ("say", "file") or not any(
                ctx.inbox.same_conversation(source, target) for source in (
                    delivery.reply_place, *(ctx.inbox.event_place(event) for event in delivery.events))
            ):
                return None
        return ctx.inbox.owner_reply_for_delivery(delivery, request.source_refs)

    def cancel_stale_send(self, request, *, before_post=False):
        # In-flight sends must first be queried for a receipt before considering a replay.
        stored = self.ctx.store.sends.get(request.id)
        if stored and stored.status in ("sent", "dry_run", "unknown", "sending") and not before_post:
            return False
        if stored and stored.verdict and stored.verdict.reason == OWNER_ALREADY_REPLIED:
            request.status, request.verdict = stored.status, stored.verdict
            return True
        if superseded(self.ctx, request.trace_id):
            request.status = "blocked"
            request.last_error = None
            request.verdict = GateVerdict(decision="block", reason=REPLACED_REASON)
            self.save_send(request, "E4", REPLACED_REASON, outcome="skipped")
            return True
        reply = self.owner_reply_for_send(request)
        if not reply:
            return False
        request.status = "blocked"
        request.last_error = None
        request.verdict = GateVerdict(decision="block", reason=OWNER_ALREADY_REPLIED)
        with self.ctx.store.transaction():
            self.save_send(request, "E4", "本人已回复，取消过时的发送", outcome="skipped")
            self.ctx.inbox.log_owner_already_replied(request.trace_id, reply, snd_id=request.id, dlv_id=request.dlv_id)
        return True

    @staticmethod
    def is_reply_ask(args):
        return not args.change and bool(re.search(
            r"代回|代替.{0,6}(?:回|答)|(?:帮|替)(?:你|本人)?.{0,8}(?:回复|答复|回一句|回一下|回吗|回么)",
            args.question))

    def stale_reply_ask(self, ask):
        if isinstance(ask.blocks, SendBlock):
            request = self.ctx.store.sends.get(ask.blocks.snd_id)
            return self.owner_reply_for_send(request) if request and request.status not in ("sent", "dry_run") else None
        if ask.blocks or not self.is_reply_ask(ask):
            return None
        dlv_id = self.meta_get("gate:reply_ask_delivery:" + ask.id)
        sources = ([self.ctx.store.deliveries.get(dlv_id)] if dlv_id else
                   self.ctx.store.deliveries.list(trace_id=ask.trace_id, node_id=ask.from_node, limit=None))
        return next((reply for source in sources if source and
                     (reply := self.ctx.inbox.owner_reply_for_delivery(source))), None)

    def _night_route(self, request):
        route = self.meta_get(NIGHT_ROUTE_PREFIX + request.id)
        return route if isinstance(route, dict) and route.get("silent_only") is True else None

    def effective_owner_target(self, request) -> OwnerTarget | None:
        target = request.target
        if not isinstance(target, OwnerTarget):
            return None
        override = self._night_route(request)
        if override:
            return OwnerTarget(owner_tier=override["owner_tier"], topic=override["topic"])
        return target

    def _is_quiet_owner_notice(self, request) -> bool:
        target = request.target
        if request.kind != "notify_owner" or not isinstance(target, OwnerTarget):
            return False
        return ((target.owner_tier == "info"
                 and (target.topic == NIGHT_WORKER_TOPIC
                      or (request.from_node == "core" and request.id.startswith("snd_notice_ask_"))
                      or self.meta_get(NIGHT_NOTIFY_PREFIX + request.id) is True))
                or self._night_route(request) is not None)

    def _assign_night_node_route(self, request):
        target = request.target
        if (request.kind != "notify_owner" or not isinstance(target, OwnerTarget)
                or target.owner_tier != "important" or request.status != "approved"
                or request.attempts or request.channel_message_id
                or self.ctx.store.get_send_route(request.id) is not None
                or self._night_route(request) is not None
                or is_alarm_request(request, self.ctx.config.current.notify.voice_bypass)):
            return
        if request.from_node == "core":
            if not request.id.startswith("snd_notice_ask_"):
                return
            ask = self.ctx.store.asks.get(request.id.removeprefix("snd_notice_"))
            if ask is None or ask.urgency == "nightly" or self._is_urgent_night_ask(ask):
                return
        else:
            text = "\n".join(part.text or "" for part in request.content if part.type == "text")
            if _URGENT_NIGHT_ASK.search(text) or _HARD_REDLINE_ASK_TEXT.search(text):
                return
        night = evaluate_night_autonomous(self.ctx)
        if night["active"] and night["suppress_non_urgent_owner_interrupts"]:
            route = {"owner_tier": "info", "topic": target.topic or NIGHT_ARCHIVE_TOPIC}
            with self.ctx.store.transaction():
                self.meta_put(NIGHT_ROUTE_PREFIX + request.id, {**route, "silent_only": True})
                self.ctx.log(request.trace_id, "E4", "gate", "夜间自主模式：非紧急重要提醒已静默降级为 info",
                             refs={"snd_id": request.id, "node_id": request.from_node},
                             detail={"target": route, "original_tier": "important"})

    def _owner_routes(self, request, tier):
        cfg = self.ctx.config.current.notify
        if self._is_quiet_owner_notice(request):
            important = (cfg.important.channel_id, cfg.important.place_id)
            return [cfg.info] if (cfg.info.channel_id, cfg.info.place_id) != important else []
        return [getattr(cfg, tier), *cfg.fallbacks]

    def resolve_target(self, request):
        target = request.target
        if isinstance(target, PlaceTarget):
            return [target.place]
        if isinstance(target, PersonTarget):
            person = self.ctx.store.persons.require(target.person_id)
            if not person.is_owner:
                places = [p.place_key for p in self.ctx.store.places.list(
                    kind="direct", peer_person_id=person.id, limit=None)]
                if not places:
                    raise AgentError("unavailable", "尚未登记对方的私聊场所")
                channels = {c.id: c for c in self.ctx.config.current.channels.channels}
                sendable = [p for p in places
                            if not ((ch := channels.get(p.split(":", 1)[0])) and ch.seen_from == "owner")]
                return sendable or places
            tier = "info"
        else:
            if request.from_node == "core" and request.id.startswith(BLOCK_NOTICE_PREFIX):
                return ["console:owner"]
            self._assign_night_node_route(request)
            tier = target.owner_tier
        routes = self._owner_routes(request, tier)
        if is_ops_alert(request):
            if request.id.startswith(OPS_CONSOLE_ALERT_PREFIX):
                return ["console:owner"]
            return list(dict.fromkeys([
                *(f"{r.channel_id}:{r.place_id}" for r in routes if r.channel_id not in {"tg", "sim_tg"}),
                "console:owner",
            ]))
        return list(dict.fromkeys(f"{r.channel_id}:{r.place_id}" for r in routes))

    def resolve_topic(self, request, place_key):
        target = self.effective_owner_target(request)
        if target is None or not target.topic:
            return None
        for route in self._owner_routes(request, target.owner_tier):
            if f"{route.channel_id}:{route.place_id}" == place_key:
                return route.topics.get(target.topic)
        return None

    def dry_run(self, request=None, dlv_id=None):
        cfg = self.ctx.config.current.gate
        if cfg.dry_run or not (cfg.dry_run_places or cfg.dry_run_channels):
            return cfg.dry_run
        try:
            places = self.resolve_target(request)[:1] if request else []
        except AgentError:
            places = []
        if dlv_id:
            delivery = self.ctx.store.deliveries.get(dlv_id)
            visited = set()
            while delivery and delivery.id not in visited:
                visited.add(delivery.id)
                if delivery.reply_place:
                    places.append(delivery.reply_place)
                else:
                    for ev in delivery.events:
                        if ev.channel_id and ev.place:
                            places.append(f"{ev.channel_id}:{ev.place.id}")
                delivery = (self.ctx.store.deliveries.get(delivery.origin_dlv_id)
                            if delivery.origin_dlv_id else None)
        return cfg.dry_run or any(p in cfg.dry_run_places
            or p.split(":", 1)[0] in cfg.dry_run_channels for p in places)

    async def dispatch(self, request):
        request = self.ctx.store.sends.get(request.id) or request
        if request.status in ("sent", "dry_run", "sending", "unknown"):
            return request
        if self.cancel_stale_send(request):
            return request
        with self.ctx.store.transaction():
            if self.dry_run(request):
                request.status = "dry_run"
                self.save_send(request, "E5", "演习模式，只记录不发送")
                return self.save_send(request, "E4", "已记录发送结果：演习未发送")
            if request.status == "failed" and request.kind == "notify_owner":
                name = "send_round:" + request.id
                previous = self.meta_get(name) or {"number": 1}
                self.meta_put(name, {"number": previous["number"] + 1,
                                     "start_attempts": request.attempts})
            request.status = "approved"
            self.save_send(request, "E4", "已记录发送裁决：准许发送")
        return await self.ctx.outbound.submit_approved(request)

    async def drain_sends(self):
        while tasks := [task for task in self.send_tasks if not task.done()]:
            await asyncio.gather(*tasks, return_exceptions=True)

    def send_in_flight(self, snd_id):
        return any(not task.done() and getattr(task, "snd_id", None) == snd_id for task in self.send_tasks)

    def spawn_voice_announce(self, request):
        """Voice bridge calls run beside the send result; the sender never waits for the speaker."""
        task = asyncio.create_task(self._maybe_voice_announce(request))
        self.voice_tasks.add(task)
        task.add_done_callback(self.voice_tasks.discard)
        return task

    async def drain_voice_announcements(self):
        while tasks := [task for task in self.voice_tasks if not task.done()]:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def drain_background(self):
        while tasks := [task for task in (*self.send_tasks, *self.voice_tasks) if not task.done()]:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _voice_client(self):
        return httpx.AsyncClient(trust_env=False)

    async def _maybe_voice_announce(self, request):
        try:
            cfg = self.ctx.config.current.notify.voice_bypass
            if not cfg or not cfg.enabled or request.id.startswith((BLOCK_NOTICE_PREFIX, OPS_CONSOLE_ALERT_PREFIX)):
                return
            if request.from_node != "core":
                delivery = self.ctx.store.deliveries.get(request.dlv_id) if request.dlv_id else None
                if delivery is None or delivery.origin_dlv_id is not None:
                    return
                if not (_is_all_owner_delivery(self.ctx, delivery) or _is_internal_system_delivery(self.ctx, delivery)):
                    return
            target = request.target
            is_alarm = is_alarm_request(request, cfg)
            if not is_alarm and target.owner_tier not in cfg.tiers:
                return
            if not is_alarm and (self._is_quiet_owner_notice(request) or is_night_voice_quiet(self.ctx)):
                return
            text = _voice_text(self.ctx, request, is_alarm, cfg.max_chars)
            if not is_alarm and target.owner_tier == "important" and cfg.l2_buffer_s > 0:
                sent_at = self.ctx.now()
                places = self._l2_reply_places(request)
                self.meta_put(L2_PENDING_PREFIX + request.id, {
                    "request_id": request.id, "text": text, "sent_at": sent_at.isoformat(),
                    "due_at": (sent_at + timedelta(seconds=cfg.l2_buffer_s)).isoformat(),
                    "dlv_id": request.dlv_id, "speaker_entity": cfg.speaker_entity,
                    "trace_id": request.trace_id, "places": places,
                    "message_id": request.channel_message_id,
                })
                return
            async with self._voice_client() as client:
                if (await self._voice_presence_ready(client, cfg, is_alarm=is_alarm)
                        and (is_alarm or not is_night_voice_quiet(self.ctx))):
                    await self._post_voice(client, cfg, request.id, text, cfg.speaker_entity, is_alarm=is_alarm)
        except Exception as exc:
            _LOG.warning("Voice announcement could not be delivered (%s)", type(exc).__name__)

    async def _voice_presence_ready(self, client, cfg, *, is_alarm=False):
        _enforce_voice_egress(cfg.endpoint)
        response = await client.get(f"{cfg.endpoint.rstrip('/')}/presence", timeout=cfg.timeout_s)
        presence = response.raise_for_status().json()
        if presence.get("ha_ready") is not True:
            return False
        if is_alarm:
            return presence.get("at_home") is not False
        return presence.get("at_home") is True and presence.get("sleeping") is False

    async def _post_voice(self, client, cfg, request_id, text, speaker_entity, *, is_alarm=False):
        _enforce_voice_egress(cfg.endpoint)
        payload = {"request_id": request_id, "text": text, "mode": "alarm" if is_alarm else "normal",
                   "bypass_sleep": is_alarm}
        if speaker_entity is not None:
            payload["speaker_entity"] = speaker_entity
        response = await client.post(f"{cfg.endpoint.rstrip('/')}/voice/announce", json=payload,
                                     timeout=cfg.alarm_timeout_s if is_alarm else cfg.timeout_s)
        return response.raise_for_status()

    def _l2_reply_places(self, request) -> list[str]:
        places: list[str] = []
        actual_route = self.ctx.store.get_send_route(request.id)
        if actual_route:
            places.append(actual_route)
        else:
            try:
                resolved = self.resolve_target(request)
                if resolved:
                    places.append(resolved[0])
            except AgentError:
                pass
        if request.dlv_id:
            dlv = self.ctx.store.deliveries.get(request.dlv_id)
            if dlv and dlv.reply_place:
                places.append(dlv.reply_place)
        return list(dict.fromkeys(p for p in places if p))

    def _owner_messaged_after(self, sent_at, places=None, *, message_id=None, peer_count=1):
        return next(owner_activity_after(self.ctx, sent_at, self.ctx.now()), None) is not None

    def cancel_stale_voice(self, key, request):
        if reply := self.owner_reply_for_send(request):
            with self.ctx.store.transaction():
                self.ctx.store.db.execute("DELETE FROM meta WHERE key=?", (key,))
                self.ctx.inbox.log_owner_already_replied(request.trace_id, reply, snd_id=request.id)
            return True
        return False

    async def flush_pending_voice_nudges(self):
        cfg = self.ctx.config.current.notify.voice_bypass
        db = self.ctx.store.db
        rows = db.execute("SELECT key, value FROM meta WHERE key GLOB ?", (L2_PENDING_PREFIX + "*",)).fetchall()
        now = self.ctx.now()
        # Only non-alarm notifications enter this buffer.
        suppressed = bool(rows) and is_night_voice_quiet(self.ctx, now)
        candidates = []
        for key, value in rows:
            try:
                pending = json.loads(value)
                due_at = datetime.fromisoformat(pending["due_at"])
                sent_at = datetime.fromisoformat(pending["sent_at"])
                request = self.ctx.store.sends.get(pending["request_id"])
                if request and self.cancel_stale_voice(key, request):
                    continue
                if now - due_at > timedelta(hours=1) or self._owner_messaged_after(sent_at):
                    db.execute("DELETE FROM meta WHERE key=?", (key,))
                    continue
                if now < due_at or suppressed or not cfg or not cfg.enabled or "important" not in cfg.tiers:
                    continue
                if request is None or self.dry_run(request, dlv_id=pending["dlv_id"]):
                    continue
                candidates.append((due_at, key, pending, sent_at, request))
            except (AgentError, httpx.HTTPError, httpx.InvalidURL, ValueError, AttributeError, KeyError, TypeError) as exc:
                _LOG.warning("Deferred voice announcement could not be delivered (%s)", type(exc).__name__)
        if not candidates:
            return
        try:
            async with self._voice_client() as client:
                if not await self._voice_presence_ready(client, cfg) or is_night_voice_quiet(self.ctx):
                    return
                ready = []
                for _, key, pending, sent_at, request in sorted(candidates):
                    if self.cancel_stale_voice(key, request):
                        continue
                    if self._owner_messaged_after(sent_at):
                        db.execute("DELETE FROM meta WHERE key=?", (key,))
                    else:
                        ready.append((key, pending))
                if not ready:
                    return
                key, pending = ready[0]
                attempt = pending.get("attempt", 0)
                request_id = pending["request_id"]
                if attempt:
                    request_id = "snd_l2_" + hashlib.sha256(f"{request_id}:{attempt}".encode()).hexdigest()[:32]
                response = await self._post_voice(client, cfg, request_id, pending["text"], pending["speaker_entity"])
                spoken = response.json().get("spoken")
                if spoken is True:
                    with self.ctx.store.transaction():
                        db.executemany("DELETE FROM meta WHERE key=?", ((key,) for key, _ in ready))
                elif spoken is False:
                    # The bridge caches a definitive skip under this request ID.
                    self.meta_put(key, {**pending, "attempt": attempt + 1})
        except (AgentError, httpx.HTTPError, httpx.InvalidURL, ValueError, AttributeError, KeyError, TypeError) as exc:
            _LOG.warning("Deferred voice announcement could not be delivered (%s)", type(exc).__name__)

    def defer(self, request):
        topic = request.target.topic or "待办"
        with self.ctx.store.transaction():
            self.ctx.store.digest.put(DigestItem(snd_id=request.id, topic=topic,
                text="\n".join(("附件：" if part.type == "file" else "") + send_part_text(self.ctx, part)
                               for part in request.content),
                from_node=request.from_node, created_at=self.ctx.now()))
            self.save_send(request, "E3", "已加入晚间汇总")
            self.save_send(request, "E4", "已记录发送裁决：等晚间一起发送")
        return request

    def owner_request(self, tier, text, *, topic=None, trace_id="system", request_id=None):
        return SendRequest(id=request_id or new_id("snd"), trace_id=trace_id, from_node="core",
            kind="notify_owner", target=OwnerTarget(owner_tier=tier, topic=topic),
            content=[SendContent(type="text", text=text)],
            content_hash=hashlib.sha256(text.encode()).hexdigest())

    async def notify_owner(self, tier, text, *, topic=None, trace_id="system"):
        return await self._submit(self.owner_request(tier, text, topic=topic, trace_id=trace_id))

    def blocked_send_notice(self, request):
        # 固定走本人控制台，不使用可配置为外部渠道的通知路由或备选。
        if self.ctx.stickers.is_auto(request):
            return None
        verdict = request.verdict
        if verdict.reason.startswith(HARD_SECRET_BLOCK_REASON):
            codes = verdict.reason.removeprefix(HARD_SECRET_BLOCK_REASON).strip("（）").split("、")
            categories = dict.fromkeys(_SECRET_NOTICE_CATEGORIES[code] for code in codes
                                       if code in _SECRET_NOTICE_CATEGORIES)
            category = "、".join(categories) or "私密凭据或附件无法检查"
        elif verdict.reason.startswith(OWNER_READONLY_BLOCK_REASON):
            category = "目标渠道只读"
        elif verdict.failed_labels:
            category = "信息权限限制"
        else:
            category = "发送策略限制"
        return self.owner_request("info", f"有一条发送申请被拦下（{category}，{request.id}）。",
            trace_id=request.trace_id, request_id=BLOCK_NOTICE_PREFIX + request.id)

    def invalidate_digest(self, snd_id):
        self.ctx.store.db.execute("DELETE FROM digest WHERE id=?", (snd_id,))
        self.ctx.store.db.execute("DELETE FROM meta WHERE key=?", ("gate:digest_batch:" + snd_id,))

    def reconcile_digest(self):
        confirmed = {}
        with self.ctx.store.transaction():
            for item in self.ctx.store.digest.list(limit=None):
                if item.sent_at:
                    continue
                original = self.ctx.store.sends.get(item.snd_id)
                if not original or original.status != "deferred":
                    self.invalidate_digest(item.snd_id)
                    continue
                batch_id = self.meta_get("gate:digest_batch:" + item.snd_id)
                aggregate = self.ctx.store.sends.get(batch_id) if batch_id else None
                if aggregate and aggregate.status in ("sent", "dry_run"):
                    confirmed.setdefault((aggregate.id, aggregate.status), []).append(item)
            for (_, status), items in confirmed.items():
                self.finish_digest_items(items, status)

    async def flush_digest(self, trace_id):
        async with self.digest_lock:
            return await self._flush_digest(trace_id)

    async def _flush_digest(self, trace_id):
        """按触发编号（timer 批或 trace）固定一份汇总。

        首次生成时把编号、所含 deferred、正文和分群快照一起写进
        `gate:digest_trigger:<trace_id>`；同一触发再次执行（重试或中断后重放）时原样复用，
        不再按当前 deferred 状态重算编号，所以已发出的汇总不会因重放而再发一次。
        只有上一份已有结果（sent/dry_run/unknown）且出现了快照之外的新 deferred 时，
        才在同一触发下开下一轮（编号带轮次）；只有分群小节变化不开新轮。
        """
        from hypo_agent.archive.deadlines import digest_labels, observe_digest

        ctx = self.ctx
        deadlines = observe_digest(ctx, trace_id)
        self.reconcile_digest()
        items = [item for request in ctx.store.sends.list(status="deferred", limit=None)
            if (item := ctx.store.digest.get(request.id)) and not item.sent_at
            and item.created_at.date() <= ctx.now().date() and not self.cancel_stale_send(request)]
        items = self.available_digest_items(items)
        group_items = group_digest.groups(ctx)
        sections = group_digest.render(group_items)
        deadline_section = deadlines.get("text")
        pin_key = "gate:digest_trigger:" + trace_id
        pin = self.meta_get(pin_key)
        round_ = 0
        if pin:
            request = ctx.store.sends.get(pin["request_id"])
            status = request.status if request else "approved"
            fresh = [i for i in items if i.snd_id not in set(pin["snd_ids"])]
            stale = bool(request and request.verdict and request.verdict.reason == OWNER_ALREADY_REPLIED)
            if not stale and (status not in ("sent", "dry_run", "unknown") or not fresh):
                if status in ("sent", "dry_run"):
                    self.finish_digest_items(self.pinned_items(pin), status)
                if status in ("sent", "dry_run", "unknown", "sending"):
                    return request if (items or sections or deadline_section) else None
                return await self.deliver_digest(trace_id, pin, request)
            round_ = pin["round"] + 1
            if not stale:
                items, deadline_section = fresh, None
        if not items and not sections and not deadline_section:
            return None
        groups = {}
        for item in items:
            groups.setdefault(item.topic, []).append(item.text)
        text = "晚间汇总\n" + "\n\n".join(
            [topic + "\n" + "\n".join(parts) for topic, parts in groups.items()]
            + (["分群小结\n" + sections] if sections else [])
            + ([deadline_section] if deadline_section else []))
        attachments = {part.file_id: part for item in items
            for part in ctx.store.sends.require(item.snd_id).content if part.type == "file"}
        content = [SendContent(type="text", text=text), *attachments.values()]
        key = "digest:" + trace_id + (f"#{round_}" if round_ else "")
        request_id = "snd_digest_" + hashlib.sha256(key.encode()).hexdigest()[:26]
        pin = {"request_id": request_id, "round": round_, "snd_ids": [i.snd_id for i in items],
               "content": [c.model_dump(mode="json") for c in content],
               "deadline_labels": [label.model_dump(mode="json") for label in digest_labels(ctx, deadlines)]
               if deadline_section else []}
        with ctx.store.transaction():
            self.meta_put(pin_key, pin)
            if sections:
                # 保存当时的分群快照，便于事后核对这份汇总依据了哪些消息。
                self.meta_put("gate:digest_groups:" + request_id,
                              [g.model_dump(mode="json") for g in group_items])
        return await self.deliver_digest(trace_id, pin, ctx.store.sends.get(request_id))

    def pinned_items(self, pin):
        return [item for snd_id in pin["snd_ids"] if (item := self.ctx.store.digest.get(snd_id))]

    async def deliver_digest(self, trace_id, pin, request):
        ctx = self.ctx
        items = self.pinned_items(pin)
        if not request:
            content = [SendContent.model_validate(c) for c in pin["content"]]
            inherited = {label.model_dump_json(): label for item in items
                for label in ctx.store.sends.require(item.snd_id).labels}
            for data in pin.get("deadline_labels", ()):
                label = Label.model_validate(data)
                inherited[label.model_dump_json()] = label
            request = SendRequest(id=pin["request_id"], trace_id=trace_id, from_node="core",
                kind="notify_owner", target=OwnerTarget(owner_tier="nightly"),
                content=content, content_hash=hashlib.sha256("".join(c.model_dump_json() for c in content).encode()).hexdigest(),
                extra_labels=list(inherited.values()), status="approved",
                verdict=GateVerdict(decision="allow", reason="权限检查放行：晚间汇总发给本人"))
            self.collect_labels(request)
            self.save_send(request, "E1", request.verdict.reason)
            self.save_send(request, "E3", "已按主题合成晚间汇总")
        with ctx.store.transaction():
            for item in items:
                self.meta_put("gate:digest_batch:" + item.snd_id, request.id)
        result = request if request.status in ("sent", "dry_run") else await self.dispatch(request)
        if result.status in ("sent", "dry_run"):
            self.finish_digest_items(items, result.status)
        for ask in ctx.store.asks.list(status="open", urgency="nightly", limit=None):
            notice = self.meta_get("gate:ask_notice:" + ask.id)
            if notice and notice["snd_id"] in set(pin["snd_ids"]):
                notice.update(delivery_snd_id=result.id, last_attempt=ctx.now().isoformat())
                self.meta_put("gate:ask_notice:" + ask.id, notice)
        if result.verdict and result.verdict.reason == OWNER_ALREADY_REPLIED:
            return await self._flush_digest(trace_id)
        return result

    def available_digest_items(self, items):
        unavailable = set()
        finished = self.ctx.store.asks.list(status_in=("answered", "expired"), limit=None)
        opened = self.ctx.store.asks.list(status="open", limit=None)
        for ask in [*finished, *opened]:
            if ask.status == "open" and ask.expires_at > self.ctx.now():
                continue
            notice = self.meta_get("gate:ask_notice:" + ask.id)
            if notice:
                unavailable.add(notice["snd_id"])
        available = []
        for item in items:
            if item.snd_id in unavailable:
                continue
            batch_id = self.meta_get("gate:digest_batch:" + item.snd_id)
            batch = self.ctx.store.sends.get(batch_id) if batch_id else None
            if batch and batch.status in ("sent", "dry_run"):
                self.finish_digest_items([item], batch.status)
            elif not batch or batch.status not in ("unknown", "sending"):
                available.append(item)
        return available

    def finish_digest_items(self, items, status):
        ctx = self.ctx
        with ctx.store.transaction():
            for item in items:
                current = ctx.store.digest.get(item.snd_id)
                original = ctx.store.sends.require(item.snd_id)
                if not current or original.status != "deferred":
                    continue
                if status == "sent":
                    current.sent_at = ctx.now()
                ctx.store.digest.put(current)
                original.status = status
                summary = "已随晚间汇总发送" if status == "sent" else "汇总演习完成，未实际发送"
                self.save_send(original, "E3", summary)
                self.save_send(original, "E4", summary)

    async def on_digest(self, event):
        return await self.flush_digest(event.bat_id)
