import asyncio
import json
import logging
from datetime import datetime, timedelta
from functools import cached_property
from time import monotonic
from hypo_agent.gate.display import clean_chat_text
from hypo_agent.inbox.paired_places import opaque_place_title
from hypo_agent.schema import (AdapterCapabilities, AdapterSent,
    AgentError, Error, OwnerTarget, PersonTarget, PlaceTarget, SendStatus)
from .degraded import enqueue_degraded_notify
from .routing import channel_for
from .transport import AdapterFailure, call, send_timeout_for
from hypo_agent.stickers.settings import supports_stickers
from .payload import PayloadFailure, prepare
from .details import SendRecords

UNKNOWN_QUERY_MAX_AGE_S = 6 * 3600
UNKNOWN_QUERY_TIMEOUT = "发送结果超过 6 小时仍未确认（可能已送达），已停止自动查询"
QUERY_LOG_INTERVAL = timedelta(hours=1)
QUERY_STATE_PREFIX = "send_query_state:"
CAPABILITIES_TTL_S = 60
FOREGROUND_UNKNOWN_PREFIX = "gate:foreground_unknown:"
FOREGROUND_DEADLINE_S = 95.0
# 会话回合最多等这么久拿发送结果；之后发送在后台继续跑完，回合先拿到 unknown。
FOREGROUND_WAIT_S = 12.0
FOREGROUND_FILE_WAIT_S = 20.0
INLINE_STICKER_TIMEOUT_S = 8.0
INLINE_STICKER_AFTER_TIMEOUT_S = 20.0
TERMINAL_STATUSES = ("sent", "failed", "blocked", "dry_run")
log = logging.getLogger(__name__)
# 发给本人的失败原因只用大白话；适配器原始报错留在发送记录里。
PLAIN_SEND_REASONS = {
    "unavailable": "渠道暂时连不上",
    "timeout": "渠道一直没回应",
    "rate_limited": "发得太频繁被限流了",
    "forbidden": "这个会话现在不让发",
    "not_found": "找不到这个会话了",
    "unauthorized": "渠道登录失效了",
    "invalid_request": "渠道不收这条消息",
}


def _replay_deferred(response=None):
    return AdapterFailure(Error(code="timeout", message="发送超时，等待后台再次核实", retryable=True),
                          response=response)


def foreground_wait(request):
    if any(part.type in ("file", "sticker") for part in request.content):
        return FOREGROUND_FILE_WAIT_S
    return FOREGROUND_WAIT_S


def _target_key(route, topic=None):
    # Telegram 的内嵌话题地址与通知配置中的同一话题共用队列。
    channel, _, place = route.partition(":")
    if channel in ("tg", "sim_tg") and ":" in place:
        route, thread = route.rsplit(":", 1)
        if topic is None:
            topic = thread
    if topic is not None:
        topic = str(topic).strip()
        if topic.isdigit():
            topic = topic.lstrip("0") or "0"
    return route, topic


def plain_send_failure(error, *, channel_name: str | None = None):
    message = error.message or ""
    label = (channel_name or "").strip() or "渠道"
    if error.code == "unauthorized" or any(x in message.lower() for x in ("auth_required", "logged_out", "登录已失效")):
        if "auth_required" in message.lower() or "logged_out" in message.lower():
            return f"{label}登录失效了，需要重新登录"
        return f"{label}登录失效了"
    if "确认未发送" in message:
        return f"{label}没确认送达"
    return PLAIN_SEND_REASONS.get(error.code, f"{label}暂时连不上")


class SendEngine(SendRecords):
    def route_busy(self, route):
        """检查能力查询和实际发送，不让后台表情抢先排进同会话的队列。"""
        route = _target_key(route)[0]
        lock = self.route_locks.get(route)
        return (lock is not None and lock.locked()) or any(
            target == route and active.locked() for (target, _), active in self.target_locks.items())

    @cached_property
    def _capabilities(self):
        return {}

    @staticmethod
    def is_ack(request):
        return request.from_node == "core" and request.id.startswith("snd_ack_")

    def _dispatch_ack(self, request):
        """只放行同一回合派工后给原会话的首条纯文字确认，不按文案猜意图。"""
        if (not request.dlv_id or request.from_node == "core" or len(request.content) != 1
                or request.content[0].type != "text" or request.origin_snd_id):
            return False
        delivery = self.ctx.store.deliveries.get(request.dlv_id)
        if not delivery or delivery.expect == "note" or delivery.node_id != request.from_node:
            return False
        if request.kind == "say" and isinstance(request.target, PlaceTarget):
            if request.target.place != delivery.reply_place:
                return False
        elif not (request.kind == "notify_owner" and isinstance(request.target, OwnerTarget)
                  and request.target.owner_tier == "info" and delivery.reply_place
                  and self.ctx.is_owner_place(delivery.reply_place)):
            return False
        last = self.ctx.store.db.execute("""
            SELECT json_extract(data,'$.detail.tool_name') FROM journal
            WHERE json_extract(data,'$.trace_id')=? AND json_extract(data,'$.refs.dlv_id')=?
              AND json_extract(data,'$.outcome')='ok'
              AND json_extract(data,'$.detail.tool_name') IN ('worker.spawn','outbox.send')
            ORDER BY rowid DESC LIMIT 1""", (request.trace_id, request.dlv_id)).fetchone()
        return bool(last and last[0] == "worker.spawn")

    def foreground_expired(self, request):
        return self.ctx.gate.meta_get(FOREGROUND_UNKNOWN_PREFIX + request.id)

    async def submit_approved(self, request):
        task = asyncio.create_task(self._send_approved(request))
        task.snd_id = request.id
        self.ctx.gate.send_tasks.add(task)
        task.add_done_callback(self.ctx.gate.send_tasks.discard)
        if self.is_ack(request) or self._dispatch_ack(request):
            return request
        wait_s = foreground_wait(request)
        done, _ = await asyncio.wait({task}, timeout=wait_s)
        if done:
            return task.result()
        # 发送仍在渠道侧进行：不取消、不重放，结果由后台任务和恢复循环按原编号落库。
        current = self.ctx.store.sends.get(request.id) or request
        if current.status in ("sent", "failed", "blocked", "dry_run"):
            return current
        # 调用方拿到的是 unknown：之后不论原请求直接返回终态还是靠查询恢复，都要按原编号补一次回告。
        self.ctx.gate.meta_put(FOREGROUND_UNKNOWN_PREFIX + request.id, True)
        self.ctx.log(request.trace_id, "E4", "gate", "前台等待到期，发送转后台核实", outcome="failed",
                     refs={"snd_id": request.id, "node_id": request.from_node},
                     detail={"reason": "foreground_wait", "wait_s": wait_s})
        return current.model_copy(update={"status": "unknown", "last_error": Error(
            code="timeout", message="渠道还没返回结果，已转后台核实", retryable=True)})

    async def _send_approved(self, request):
        try:
            result = await self.send(request)
        except AgentError as exc:
            request.status, request.last_error = "failed", exc.error
            result = request
        self.ctx.gate.save_send(result, "E4", {"sent": "发送完成", "failed": "发送失败",
            "unknown": "发送结果不明", "dry_run": "演习完成，只记录未发送"}.get(result.status, "已记录发送结果"),
            outcome="failed" if result.status in ("failed", "unknown") else "ok")
        if (request.kind == "notify_owner" and isinstance(request.target, OwnerTarget)
                and result.status == "sent"):
            self.ctx.gate.spawn_voice_announce(result)
        if self.foreground_expired(request):
            await self.notify_recovered(result)
        return result

    def round_state(self, request):
        row = self.ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
            ("send_round:" + request.id,)).fetchone()
        return json.loads(row[0]) if row else {"number": 1, "start_attempts": 0}

    def round_attempts(self, request):
        return request.attempts - self.round_state(request)["start_attempts"]

    def query_state(self, request):
        row = self.ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
            (QUERY_STATE_PREFIX + request.id,)).fetchone()
        return json.loads(row[0]) if row else None

    def _clear_query_state(self, request):
        self.ctx.store.db.execute("DELETE FROM meta WHERE key=?", (QUERY_STATE_PREFIX + request.id,))

    def record(self, request, summary, *, phase, outcome="ok", adapter_response=None, wake=True):
        if request.status not in TERMINAL_STATUSES:
            return super().record(request, summary, phase=phase, outcome=outcome, adapter_response=adapter_response)
        with self.ctx.store.transaction():
            self._clear_query_state(request)
            snapshot = self.detail_snapshot(request)
            if request.status == "failed" and snapshot and adapter_response and "partial_failure" in adapter_response:
                snapshot["partial_failure"] = adapter_response["partial_failure"]
                self.save_detail_snapshot(request, snapshot)
            if request.status == "sent" and snapshot and snapshot.get("degraded"):
                outcome = "failed"
                log.warning("Owner notification %s reached only the console after adapter failure", request.id)
                enqueue_degraded_notify(self.ctx.store, request, snapshot, self.ctx.now())
            stored = super().record(request, summary, phase=phase, outcome=outcome, adapter_response=adapter_response)
            if request.status == "sent" and (route := self.ctx.store.get_send_route(request.id)):
                payload = (snapshot or {}).get("content")
                parts = tuple(part["type"] for part in payload) if payload is not None else None
                self.ctx.behavior.queue_sent(request, route, phase, parts=parts)
        if wake and request.status == "sent":
            self.wake_sent(request)
        return stored

    def wake_sent(self, request):
        for waiter in self.ctx.voice_waiters.get(request.trace_id, ()):
            waiter.set()

    def send_detail(self, request, phase, adapter_response):
        detail = super().send_detail(request, phase, adapter_response)
        if request.status == "sent":
            snapshot = self.detail_snapshot(request)
            if snapshot and snapshot.get("degraded"):
                detail.update(degraded=True, fallback_from=snapshot["fallback_from"])
        return detail

    def query_deferred(self, request):
        state = self.query_state(request)
        return bool(state and datetime.fromisoformat(state["next_at"]) > self.ctx.now())

    def _first_query_at(self, request, now):
        row = self.ctx.store.db.execute("""SELECT json_extract(data,'$.at') FROM journal
            WHERE json_extract(data,'$.refs.snd_id')=? ORDER BY rowid ASC LIMIT 1""", (request.id,)).fetchone()
        return datetime.fromisoformat(row[0]) if row and row[0] else now

    async def failed(self, request, error, *, adapter_response=None, deadline=None):
        request.status, request.last_error = "failed", error
        summary = "快速确认未能确认送达，不再尝试" if self.is_ack(request) else "这条消息发送失败，已停止重试"
        self.record(request, summary, phase="result", outcome="failed", adapter_response=adapter_response)
        if request.kind == "notify_owner" or self.is_ack(request) or self.ctx.stickers.is_auto(request):
            return request
        if deadline is not None and asyncio.get_running_loop().time() >= deadline:
            return request
        try:
            ctx = self.ctx
            route = ctx.store.get_send_route(request.id)
            if not route and isinstance(request.target, PlaceTarget):
                route = request.target.place
            place = ctx.store.places.get(route) if route else None
            target_name = ""
            if place and not opaque_place_title(place.title, route):
                target_name = clean_chat_text(ctx, place.title)
            if not target_name and isinstance(request.target, PersonTarget):
                person = ctx.store.persons.get(request.target.person_id)
                if person and not opaque_place_title(person.name, person.id):
                    target_name = clean_chat_text(ctx, person.name)
            ch_id, _, ch_obj = channel_for(ctx, route) if route else ("", "", None)
            channel_label = (getattr(ch_obj, "title", None) or ch_id or None) if ch_obj else None
            reason = plain_send_failure(error, channel_name=channel_label)
            whom = f"发给「{target_name}」的" if target_name else "有条"
            if error.message == UNKNOWN_QUERY_TIMEOUT:
                message = f"刚才{whom}消息过了 6 小时还没确认送到（可能其实已经到了），我不再查了，你方便时看一眼。"
            elif error.code == "duplicate":
                if adapter_response and adapter_response.get("partial_failure"):
                    message = f"刚才{whom}消息，{error.message}"
                else:
                    message = f"刚才{whom}消息只送达了一部分，其余内容发送失败，请先核对收到的内容。"
            else:
                message = f"刚才{whom}消息没发出去（{reason}），已经停了不再自动重试，要补发的话跟我说一声。"
            async with asyncio.timeout_at(deadline):
                await self.ctx.gate.notify_owner("info", message, trace_id=request.trace_id)
        except Exception:
            self.ctx.log(request.trace_id, "A4", "error", "发送失败的通知未能送达", outcome="failed",
                         refs={"snd_id": request.id})
        return request

    def intent(self, request, route, *, replay=False, fallback_from=()):
        request.status, request.attempts = "sending", request.attempts + 1
        request.last_error = None
        with self.ctx.store.transaction():
            self.ctx.store.set_send_route(request.id, route)
            snapshot = self.destination_snapshot(request, route, replay=replay)
            if fallback_from:
                snapshot.update(degraded=True, fallback_from=list(fallback_from))
            self.save_detail_snapshot(request, snapshot)
            self.record(request, "登记发送", phase="intent")

    def _report_failover_error(self, channel_id: str, error: Error) -> None:
        message = (error.message or "").lower()
        is_breaker = "circuit_open" in message or "kick_breaker" in message
        if not is_breaker:
            if error.code not in ("unavailable", "unauthorized"):
                return
            if any(marker in message for marker in ("needs_review", "pending", "查询结果缺少消息编号", "发送结果尚未确认")):
                return
        report = getattr(getattr(self.ctx, "switchboard", None), "report_primary_failure", None)
        if callable(report):
            report(channel_id, error.code, detail=error.message or "")

    def cached_can_send(self, channel):
        cached = self._capabilities.get((channel.id, channel.endpoint))
        if cached and cached[0] > monotonic():
            return cached[1].can_send and not cached[1].read_only
        return channel.kind == "simulated" and channel.seen_from == "assistant"

    async def adapter_capabilities(self, channel, *, timeout_cap=None):
        key = (channel.id, channel.endpoint)
        cached = self._capabilities.get(key)
        if cached is not None and cached[0] > monotonic():
            caps = cached[1]
        else:
            self._capabilities.pop(key, None)
            caps = await call(self.ctx, channel, "GET", "/v1/capabilities", AdapterCapabilities,
                              timeout_cap=timeout_cap)
            self._capabilities[key] = (monotonic() + CAPABILITIES_TTL_S, caps)
        return caps

    async def check(self, request, channel, *, timeout_cap=None):
        if channel is None:
            raise AdapterFailure(Error(code="not_found", message="原发送渠道已被删除"))
        if not channel.enabled or channel.seen_from == "owner":
            raise AdapterFailure(Error(code="forbidden", message="渠道已停用或只读"))
        caps = await self.adapter_capabilities(channel, timeout_cap=timeout_cap)
        if any(part.type == "sticker" for part in request.content) and not supports_stickers(channel, caps):
            raise AdapterFailure(Error(code="forbidden", message="目标渠道不支持表情"))
        if caps.read_only or not caps.can_send:
            raise AdapterFailure(Error(code="forbidden", message="适配器不允许发送消息"))
        if any(content.type == "file" for content in request.content) and not caps.can_send_file:
            raise AdapterFailure(Error(code="forbidden", message="适配器不支持发送附件"))
        if caps.max_text_len <= 0 and any(part.type == "text" and part.text for part in request.content):
            raise AdapterFailure(Error(code="forbidden", message="适配器不支持发送文字"))
        return caps

    def pause_duration(self, error):
        interval = self.ctx.config.current.runtime.retry_interval_s
        return max(interval, error.retry_after_s or 0)

    async def pause(self, error):
        await asyncio.sleep(self.pause_duration(error))

    async def query(self, request, route, *, allow_replay=True, deadline=None, replay_budget=0):
        ack = self.is_ack(request)
        if ack:
            queried = self.ctx.store.db.execute(
                "SELECT 1 FROM journal WHERE json_extract(data,'$.module')='A4' "
                "AND json_extract(data,'$.refs.snd_id')=? "
                "AND json_extract(data,'$.detail.phase')='query_intent' LIMIT 1",
                (request.id,)).fetchone()
            if queried:
                await self.failed(request, Error(code="unavailable", message="快速确认已查询过，不再查询"),
                                  deadline=deadline)
                return False
        channel_id, place_id, channel = channel_for(self.ctx, route)
        if channel_id == "comms":
            self.ctx.comms.record_director_answer(place_id, request, phase="query_result")
            return False
        if channel_id == "console":
            request.status, request.channel_message_id = "sent", request.id
            request.last_error = None
            self.record(request, "发送查询结果", phase="query_result")
            return False
        if channel is None:
            await self.failed(request, Error(code="not_found", message="原发送渠道已被删除"), deadline=deadline)
            return False
        state = None if ack else self.query_state(request)
        logged_intent = (not state or not state["attempts"] or
                         self.ctx.now() - datetime.fromisoformat(state["last_logged_at"]) >= QUERY_LOG_INTERVAL)
        if logged_intent:
            self.record(request, "准备查询上次发送的结果", phase="query_intent")
        try:
            loop = asyncio.get_running_loop()
            timeout_cap = min(10.0, deadline - loop.time()) if deadline is not None else None
            result = await call(self.ctx, channel, "GET", f"/v1/send/{request.id}", SendStatus,
                                timeout_cap=timeout_cap)
            request.last_error = None
            if result.state == "sent":
                if not result.channel_message_id:
                    raise AdapterFailure(Error(code="unavailable", message="查询结果缺少消息编号", retryable=True))
                request.status, request.channel_message_id = "sent", result.channel_message_id
                request.last_error = None
                self.record(request, "发送查询结果", phase="query_result",
                            adapter_response=result.model_dump(mode="json", exclude_none=True))
                return False
            if ack:
                self.record(request, "发送查询结果", phase="query_result",
                            adapter_response=result.model_dump(mode="json", exclude_none=True))
                await self.failed(request, Error(code="unavailable", message="渠道未见过快速确认，不再发送"),
                                  deadline=deadline)
                return False
            if state and state.get("needs_review"):
                raise AdapterFailure(Error(code="unavailable", message="needs_review: 原发送任务缺少终态回执",
                                           retryable=True))
            if not allow_replay or (deadline is not None and deadline - loop.time() < replay_budget):
                raise _replay_deferred(result.model_dump(mode="json", exclude_none=True))
            request.status = "sending"
            self.record(request, "发送查询结果", phase="query_result",
                        adapter_response=result.model_dump(mode="json", exclude_none=True))
            return True
        except AdapterFailure as exc:
            self._capabilities.pop((channel.id, channel.endpoint), None)
            self._report_failover_error(channel.id, exc.error)
            # A retryable conflict means the adapter owns a partially delivered
            # batch. Resume that snd_id only. An uncertain part must keep polling.
            if (exc.error.code == "duplicate" and exc.error.retryable and not ack and allow_replay
                    and not (state and state.get("needs_review"))
                    and (deadline is None or deadline - loop.time() >= replay_budget)):
                request.status = "sending"
                self.record(request, "部分送达，原渠道续发", phase="query_result", adapter_response=exc.response)
                return "partial"
            if ack or exc.terminal:
                await self.failed(request, exc.error, adapter_response=exc.response, deadline=deadline)
            else:
                await self._query_failed(request, exc, state, logged_intent=logged_intent, deadline=deadline)
            return False

    async def _query_failed(self, request, exc, state, *, logged_intent, deadline=None):
        now = self.ctx.now()
        first_at = datetime.fromisoformat(state["first_at"]) if state else self._first_query_at(request, now)
        review = exc.error.message.startswith("needs_review:") or bool(state and state.get("needs_review"))
        overdue = (now - first_at).total_seconds() >= UNKNOWN_QUERY_MAX_AGE_S
        if overdue and not review:
            await self.failed(request, Error(code="timeout", message=UNKNOWN_QUERY_TIMEOUT),
                              adapter_response=exc.response, deadline=deadline)
            return

        error_key = f"{exc.error.code}: {exc.error.message}"
        changed = bool(state and state["last_error"] != error_key)
        log_result = logged_intent or changed
        attempts = 1 + (state["attempts"] if state else 0)
        interval = self.ctx.config.current.runtime.retry_interval_s
        schedule = (max(interval, 5), 15, 60, 300)
        delay = max(schedule[min(attempts - 1, 3)], exc.error.retry_after_s or 0)
        next_state = {"first_at": first_at.isoformat(), "attempts": attempts,
                      "next_at": (now + timedelta(seconds=delay)).isoformat(), "last_error": error_key,
                      "last_logged_at": now.isoformat() if log_result else state["last_logged_at"]}
        if review:
            next_state["needs_review"] = True
        with self.ctx.store.transaction():
            if overdue and review:
                if not (state and state.get("review_overdue")):
                    self.ctx.log(request.trace_id, "A4", "error", "发送复核超过 6 小时，继续按原编号查询",
                                 outcome="failed", refs={"snd_id": request.id}, detail={"reason": "review_overdue"})
                next_state["review_overdue"] = True
            if not logged_intent and changed:
                self.record(request, "准备查询上次发送的结果", phase="query_intent")
            request.status, request.last_error = "unknown", exc.error
            if log_result:
                self.record(request, "发送查询结果", phase="query_result", outcome="failed", adapter_response=exc.response)
            else:
                self.ctx.store.sends.put(request)
            self.ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",
                                      (QUERY_STATE_PREFIX + request.id, json.dumps(next_state, ensure_ascii=False)))

    async def _defer_replay(self, request, deadline):
        await self._query_failed(request, _replay_deferred(), self.query_state(request), logged_intent=True,
                                 deadline=deadline)
        return request

    def _is_dry_run_route(self, route):
        gate = self.ctx.config.current.gate
        return gate.dry_run or route in gate.dry_run_places or route.split(":", 1)[0] in gate.dry_run_channels

    def dry_run(self, request, route):
        if self._is_dry_run_route(route):
            request.status, request.last_error = "dry_run", None
            with self.ctx.store.transaction():
                self._clear_query_state(request)
                return self.ctx.store.sends.put(request, self.ctx.entry(
                    request.trace_id, "E5", "gate", "演习模式，只记录不发送",
                    refs={"snd_id": request.id}))
        return None

    def _confirmed_send(self, request, result, *, console=False):
        request.status, request.channel_message_id = "sent", result.channel_message_id
        request.last_error = None
        response = None if console else result.model_dump(mode="json", exclude_none=True)
        return self.record(request, "消息已发送", phase="result", adapter_response=response)

    async def _post_stickers(self, parent, route, channel, caps, parts, position, deadline):
        """One independent attempt under the parent's target lock. Never retry a late reaction."""
        child = self.ctx.stickers.child_request(parent, parts, position)
        async with self.locks.setdefault(child.id, asyncio.Lock()):
            if self.ctx.store.sends.get(child.id):
                return
            try:
                timeout_limit = INLINE_STICKER_TIMEOUT_S if position == "before" else INLINE_STICKER_AFTER_TIMEOUT_S
                budget = min(timeout_limit, deadline - asyncio.get_running_loop().time() - 1)
                if budget <= 0:
                    return
                async with asyncio.timeout(budget):
                    approved = await self.ctx.gate.approve_inline_sticker(child)
                    if approved.id != child.id or approved.status != "approved":
                        return
                    child = approved
                    if self.ctx.gate.cancel_stale_send(child, before_post=True) or self.dry_run(child, route):
                        return
                    self.intent(child, route)
                    body = prepare(self.ctx, child, route, caps)
                    with self.ctx.store.transaction():
                        self.capture_payload(child, route, body)
                        self.record(child, "调用适配器", phase="attempt")
                    result = await call(self.ctx, channel, "POST", "/v1/send", AdapterSent,
                                        body.model_dump(mode="json", exclude_none=True), timeout_cap=budget)
                self._confirmed_send(child, result)
                return True
            except Exception as exc:
                error = (exc.error if isinstance(exc, (AgentError, AdapterFailure)) else
                         Error(code="timeout" if isinstance(exc, TimeoutError) else "unavailable",
                               message=f"自动表情未确认，跳过重发（{type(exc).__name__}）"))
                await self.failed(child, error)

    async def drive(self, request, routes, *, replay=False, timeout=FOREGROUND_DEADLINE_S):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        index = 0
        files = sum(part.type in ("file", "sticker") for part in request.content)
        post_budget = send_timeout_for(files)
        replay_budget = 0.0
        deadline_error = Error(code="timeout", message="发送超过前台等待期限", retryable=True)
        primary_retried = False
        failed_channels = []
        while True:
            remaining = deadline - loop.time()
            if replay_budget and remaining < replay_budget:
                return await self._defer_replay(request, deadline)
            if remaining <= 0:
                return await self.failed(request, request.last_error or deadline_error, deadline=deadline)
            limit = 1 if self.is_ack(request) else self.ctx.config.current.runtime.retries + 1
            if not replay and request.kind == "notify_owner":
                limit = max(limit, len(routes) + (1 if primary_retried else 0))
            if self.round_attempts(request) >= limit:
                return await self.failed(request, request.last_error or Error(
                    code="unavailable", message="发送尝试次数已用完"), deadline=deadline)
            route = routes[index]
            if self.ctx.gate.cancel_stale_send(request, before_post=True):
                return request
            dry_run = self.dry_run(request, route)
            if dry_run:
                return dry_run
            fallback_from = failed_channels if request.kind == "notify_owner" and route == "console:owner" else ()
            # 查询已持久化恢复状态。等前置检查结束，再登记这次前台重放。
            if not replay_budget:
                self.intent(request, route, replay=replay, fallback_from=fallback_from)
            channel_id, place_id, channel = channel_for(self.ctx, route)
            try:
                if channel_id == "comms":
                    return self.ctx.comms.record_director_answer(place_id, request, phase="result")
                if channel_id == "console":
                    result = AdapterSent(channel_message_id=request.id)
                else:
                    # 首次能力查询也要按序，避免后来的请求抢先拿到能力。查完即放开其他话题。
                    async with self.route_locks.setdefault(_target_key(route)[0], asyncio.Lock()):
                        caps = await self.check(request, channel, timeout_cap=deadline - loop.time())
                    dry_run = self.dry_run(request, route)
                    if dry_run:
                        return dry_run
                    if self.ctx.gate.cancel_stale_send(request, before_post=True):
                        return request
                    body = prepare(self.ctx, request, route, caps, replay=replay)
                    files = sum(part.type in ("file", "sticker") for part in body.content)
                    post_budget = send_timeout_for(files)
                    wire = body.model_dump(mode="json", exclude={"topic"} if body.topic is None else set())
                    # 以适配器实际支持的话题为准。失败通知和改投均在锁外执行。
                    key = _target_key(route, body.topic)
                    async with self.target_locks.setdefault(key, asyncio.Lock()):
                        if self.ctx.gate.cancel_stale_send(request, before_post=True):
                            return request
                        if dry_run := self.dry_run(request, route):
                            return dry_run
                        plan = await self.ctx.stickers.inline_plan(
                            request, route, caps, replay=replay, remaining=deadline - loop.time())
                        images = self.ctx.stickers.selected_parts(plan) if plan else []
                        if images and plan["before"]:
                            delivered = await self._post_stickers(request, route, channel, caps, images[:1],
                                                                  "before", deadline)
                            images = images[1:] if delivered else []
                        if self.ctx.gate.cancel_stale_send(request, before_post=True):
                            return request
                        if replay_budget:
                            if deadline - loop.time() < replay_budget:
                                return await self._defer_replay(request, deadline)
                            self.intent(request, route, replay=True)
                        with self.ctx.store.transaction():
                            self.capture_payload(request, route, body)
                            self.record(request, "调用适配器", phase="attempt")
                        remaining = deadline - loop.time()
                        if replay_budget and remaining < replay_budget:
                            return await self._defer_replay(request, deadline)
                        if remaining <= 0:
                            raise AdapterFailure(deadline_error)
                        replay_budget = 0.0
                        result = await call(self.ctx, channel, "POST", "/v1/send", AdapterSent, wire,
                                            timeout_cap=remaining)
                        sent = self._confirmed_send(request, result)
                        if images:
                            await self._post_stickers(request, route, channel, caps, images, "after", deadline)
                        return sent
                return self._confirmed_send(request, result, console=True)
            except PayloadFailure as exc:
                return await self.failed(request, exc.error, adapter_response=exc.response, deadline=deadline)
            except AdapterFailure as exc:
                if channel is not None:
                    self._capabilities.pop((channel.id, channel.endpoint), None)
                    self._report_failover_error(channel.id, exc.error)
                if replay_budget:
                    if deadline - loop.time() < replay_budget:
                        return await self._defer_replay(request, deadline)
                    self.intent(request, route, replay=True)
                    replay_budget = 0.0
                request.last_error = exc.error
                if self.is_ack(request):
                    if exc.ambiguous:
                        request.status = "unknown"
                        return self.record(request, "快速确认的发送结果不明，留待恢复时查询一次",
                                           phase="result", outcome="failed", adapter_response=exc.response)
                    return await self.failed(request, exc.error, adapter_response=exc.response, deadline=deadline)
                if exc.ambiguous:
                    request.status = "unknown"
                    self.record(request, "发送结果不明", phase="result", outcome="failed",
                                adapter_response=exc.response)
                    delay = self.pause_duration(exc.error)
                    allow_replay = (not (files and exc.error.code == "timeout")
                                    and deadline - loop.time() >= post_budget + delay + 5.0)
                    resume = await self.query(request, route, allow_replay=allow_replay, deadline=deadline,
                                              replay_budget=post_budget + delay)
                    if not resume:
                        return request
                    if resume == "partial":
                        routes = routes[:index + 1]
                    replay = True
                    replay_budget = post_budget
                else:
                    self.record(request, "本次发送失败", phase="result", outcome="failed",
                                adapter_response=exc.response)
                    if (request.kind == "notify_owner" and index == 0 and not primary_retried
                            and exc.error.code == "unavailable" and exc.error.retryable
                            and self.round_attempts(request) < limit):
                        primary_delay = min(self.ctx.config.current.runtime.retry_interval_s, 1.5)
                        if deadline - loop.time() > primary_delay:
                            primary_retried = True
                            await asyncio.sleep(primary_delay)
                            continue
                    if index + 1 < len(routes) and self.round_attempts(request) < limit:
                        if channel_id not in failed_channels:
                            failed_channels.append(channel_id)
                        index += 1
                        replay = False  # 只有换到新路线才重新解析话题。
                        if request.kind == "notify_owner":
                            continue
                    elif not exc.error.retryable:
                        return await self.failed(request, exc.error, adapter_response=exc.response, deadline=deadline)
                if self.round_attempts(request) >= limit:
                    return await self.failed(request, exc.error, adapter_response=exc.response, deadline=deadline)
                if deadline - loop.time() <= self.pause_duration(exc.error) + replay_budget:
                    if replay_budget:
                        return await self._defer_replay(request, deadline)
                    return await self.failed(request, exc.error, adapter_response=exc.response, deadline=deadline)
                await self.pause(exc.error)
