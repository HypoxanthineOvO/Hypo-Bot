import asyncio
import hashlib
from ulid import ULID
from hypo_agent.realtime import superseded
from hypo_agent.schema import AgentError, Error, Delivery, ToolInvocation
from hypo_agent.core.labels import delivery_groups, unique
from .commentary_hook import cancel_delayed_ack
from .context_inject import (read_context, render_behavior, reset_on_generation_change, save_context,
                             visibility_revision, with_delivery_facts)
from .wording import spaced
from .journal import delivery_entry, queue_time


async def _execute_lightweight(self, delivery):
    ctx = self.ctx
    if superseded(ctx, delivery.trace_id):
        return
    node = ctx.store.nodes.require(delivery.node_id)
    await render_behavior(ctx, node, delivery)
    if superseded(ctx, delivery.trace_id):
        return
    if delivery.status == "queued":
        delivery.status, delivery.submitted_at = "submitted", ctx.now()
        ctx.store.deliveries.put(delivery, delivery_entry(ctx, delivery, "正在处理私聊问候"))
    await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="lightweight_reply",
        name="outbox.send", arguments={"target": {"place": delivery.reply_place},
            "content": [{"type": "text", "text": delivery.facts["lightweight_reply"]}],
            "source_refs": [event.id for event in delivery.events]}))
    delivery.status, delivery.finished_at = "finished", ctx.now()
    self._finish(delivery)
    await self.settle_batch(delivery.trace_id)


async def _execute(self, delivery):
    ctx = self.ctx
    node = ctx.store.nodes.require(delivery.node_id)
    await self._isolate(node)
    delivery = ctx.store.deliveries.require(delivery.id)
    if delivery.status not in ("queued", "submitted"):
        return
    idle_limit = ctx.config.current.runtime.delivery_timeout_s
    max_limit = max(idle_limit * 4, 600.0) if idle_limit >= 10 else idle_limit * 4
    queued_at = queue_time(ctx, delivery)

    def remaining_total():
        return max_limit - max(0.0, (ctx.now() - queued_at).total_seconds())

    def timeout_error():
        return Error(code="timeout", message="派送超过时限")

    if delivery.status == "queued" and remaining_total() <= 0:
        await self._failed(delivery, timeout_error())
        return
    node = ctx.store.nodes.require(delivery.node_id)
    bootstrap = ctx.nodes.bootstrap(node)
    refresh_bootstrap = self.backend.refresh_bootstrap

    async def ensure_current():
        try:
            async with asyncio.timeout(max(0, remaining_total())):
                updated = await self.ensure(node, bootstrap)
        except TimeoutError:
            record_setup_error(ctx, delivery, timeout_error())
            raise
        except AgentError as exc:
            record_setup_error(ctx, delivery, exc.error)
            raise
        except ConnectionError:
            record_setup_error(ctx, delivery, Error(code="unavailable", message="会话底座连接中断", retryable=True))
            raise
        current = ctx.store.nodes.require(node.id)
        if current.session_ref != updated:
            if current.session_ref:
                ctx.log(delivery.trace_id, "D4", "error", "会话配置已变更，换用新会话并重新注入上下文",
                        refs={"dlv_id": delivery.id, "node_id": node.id},
                        detail={"reason": "bootstrap_changed", "old_ref": current.session_ref, "new_ref": updated})
            # A cleared pointer can recover an existing session. Keep its read labels in that case.
            if refresh_bootstrap and current.session_ref:
                current.seen_labels = []
            current.session_ref = updated
            ctx.store.nodes.put(current)
        return updated

    ref = node.session_ref
    # Pi ensure checks the current ref under the per-node lock. Submitted
    # deliveries still need recovery before checking their remote state.
    ensure_probes = (delivery.status == "queued" and refresh_bootstrap
                     and getattr(self.backend, "ensure_checks_status", False))
    rebuilt = bool(ref and not ensure_probes and await self.status(ref) == "missing")
    if rebuilt:
        ref = await self._rebuild_delivery(node, bootstrap, delivery)
    checked = not ref or (delivery.status == "queued" and not rebuilt and refresh_bootstrap)
    try:
        if checked:
            ref = await ensure_current()
        state = await self.has_delivery(ref, delivery.id)
        if refresh_bootstrap and not checked and not rebuilt and state == "absent":
            updated = await ensure_current()
            if updated != ref:
                ref = updated
                state = await self.has_delivery(ref, delivery.id)
    except TimeoutError:
        await self._failed(delivery, timeout_error())
        return
    delivery = ctx.store.deliveries.require(delivery.id)
    if delivery.node_id != node.id or delivery.status not in ("queued", "submitted"):
        return
    if state == "interrupted":
        # Consume the previous attempt's terminal event before admitting this ID again.
        await self._consume(ref, node.id)
        delivery = ctx.store.deliveries.require(delivery.id)
        if delivery.status not in ("queued", "submitted"):
            return
    if state in ("absent", "interrupted") and remaining_total() <= 0:
        await self._failed(delivery, timeout_error())
        return
    if state in ("absent", "interrupted"):
        await reset_on_generation_change(ctx, self.backend, node, delivery, ref)
        # 预热期间派送可能已被取消、改派或被新一批消息取代，不能用旧对象覆盖。
        delivery = ctx.store.deliveries.require(delivery.id)
        if (delivery.node_id != node.id or delivery.status not in ("queued", "submitted")
                or superseded(ctx, delivery.trace_id)):
            return
    if delivery.status == "queued" or state in ("absent", "interrupted") or rebuilt:
        was_queued = delivery.status == "queued" or rebuilt
        had_submitted = (not was_queued and ctx.store.db.execute(
            "SELECT 1 FROM journal WHERE json_extract(data,'$.module')='D4' "
            "AND json_extract(data,'$.refs.dlv_id')=? "
            "AND json_extract(data,'$.detail.status')='submitted' LIMIT 1",
            (delivery.id,)).fetchone() is not None)
        candidate = None
        if state in ("absent", "interrupted"):
            node = ctx.store.nodes.require(node.id)
            config_version = ctx.config.version
            candidate = await read_context(ctx, node, delivery, ref)
            await ctx.store.wait_for_write_idle()
            context, snapshot, labels, revision = candidate
            current = ctx.store.nodes.require(node.id)
            if (revision != visibility_revision(ctx.store)
                    or current.session_ref != ref or current.kind != node.kind or current.places != node.places
                    or ctx.config.version != config_version or ctx.store.deliveries.get(delivery.id) != delivery
                    or superseded(ctx, delivery.trace_id)):
                return
        enforce = ctx.config.current.gate.enforce_label_levels
        if enforce:
            reads, source = delivery_groups(ctx.store, delivery.id)
        with ctx.store.transaction():
            current = ctx.store.deliveries.require(delivery.id)
            if (current.node_id != node.id or current.status not in ("queued", "submitted")
                    or superseded(ctx, current.trace_id)):
                return
            delivery = current
            delivery.status, delivery.submitted_at = "submitted", ctx.now()
            delivery.attempts += 1
            node = ctx.store.nodes.require(node.id)
            if candidate is not None:
                delivery.context = context
                save_context(ctx.store, delivery.id, snapshot, labels)
            if enforce:
                node.seen_labels = unique([*node.seen_labels, *reads, *(labels if candidate else ()), *source])
                ctx.store.nodes.put(node)
            entry = (delivery_entry(ctx, delivery, spaced(f"正在把派送交给{node.name}"))
                     if was_queued or not had_submitted else None)
            ctx.store.deliveries.put(delivery, entry)
        try:
            if state in ("absent", "interrupted"):
                rendered = await render_behavior(ctx, node, delivery)
                if superseded(ctx, delivery.trace_id):
                    return
                await self.submit(ref, with_delivery_facts(ctx, node, rendered, publish=True))
            # 上下文水位等会话报告本轮结束（turn_end）才推进，提交后失败的消息下轮仍会带上。
            if delivery.last_error is not None:
                delivery.last_error = None
                ctx.store.deliveries.put(delivery)
        except ConnectionError:
            err = Error(code="unavailable", message="会话底座连接中断", retryable=True)
            if delivery.last_error != err:
                delivery.last_error = err
                ctx.store.deliveries.put(delivery, delivery_entry(ctx, delivery, "等待会话底座就绪后重交", outcome="failed"))
            raise
        except AgentError as exc:
            if exc.error.retryable and delivery.last_error != exc.error:
                delivery.last_error = exc.error
                ctx.store.deliveries.put(delivery, delivery_entry(ctx, delivery, "等待会话底座就绪后重交", outcome="failed"))
            # 保留 submitted 意图，下一次先查询，不能直接盲重交。
            raise
    if (state == "finished" or remaining_total() <= 0) and ctx.store.deliveries.require(delivery.id).status == "submitted":
        try:
            async with asyncio.timeout(5):
                await self._consume(ref, node.id)
        except TimeoutError:
            pass
        if ctx.store.deliveries.require(delivery.id).status != "submitted":
            return
    if remaining_total() <= 0:
        await self._failed(delivery, Error(code="timeout", message="派送超过时限"))
        return
    loop = asyncio.get_running_loop()
    started = loop.time()
    last_progress = started
    max_deadline = started + max(0.0, remaining_total())
    poll = None

    async def stop_poll():
        if poll is not None and not poll.done():
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)

    try:
        while not superseded(ctx, delivery.trace_id) and ctx.store.deliveries.require(delivery.id).status == "submitted":
            now = loop.time()
            idle_left = idle_limit - (now - last_progress)
            total_left = max_deadline - now
            if total_left <= 0:
                await stop_poll()
                await self._failed(delivery, Error(code="timeout", message="派送超过时限"))
                return
            if idle_left <= 0:
                # Core 侧没有新事件不等于会话卡死：Host 刚报告过模型流式输出或工具执行就顺延，
                # 并继续等同一个在途轮询，不取消它，以免丢掉即将到来的终态。
                active_ago = await host_activity(self.backend, ref)
                if active_ago is not None and active_ago < idle_limit:
                    last_progress = loop.time() - active_ago
                    continue
                await stop_poll()
                await self._failed(delivery, Error(code="timeout", message="派送超过时限"))
                return
            if poll is None:
                poll = asyncio.create_task(self._consume(ref, node.id))
            done, _ = await asyncio.wait({poll}, timeout=min(idle_left, total_left))
            if not done:
                continue
            finished, poll = poll, None
            consumed = finished.result()
            if consumed > 0:
                last_progress = loop.time()
            if ctx.store.deliveries.require(delivery.id).status == "submitted":
                now = loop.time()
                poll_delay = .01 if consumed else min(.15, max(.005, idle_limit / 4))
                sleep_for = min(poll_delay, max(0.0, idle_limit - (now - last_progress)), max(0.0, max_deadline - now))
                if sleep_for > 0:
                    await asyncio.sleep(sleep_for)
    finally:
        await stop_poll()


async def host_activity(backend, ref):
    """Seconds since the session host last saw model or tool activity, or None when it cannot tell."""
    detail = getattr(backend, "status_detail", None)
    if detail is None:
        return None
    try:
        async with asyncio.timeout(2):
            data = await detail(ref)
    except (TimeoutError, AgentError, ConnectionError):
        return None
    idle_ms = data.get("idle_ms")
    if data.get("status") != "busy" or idle_ms is None:
        return None
    return idle_ms / 1000


def record_setup_error(ctx, delivery, error):
    current = ctx.store.deliveries.require(delivery.id)
    if current.status in ("queued", "submitted") and current.last_error != error:
        current.last_error = error
        ctx.store.deliveries.put(current, delivery_entry(ctx, current, "建立接收会话失败", outcome="failed"))


async def _failed(self, delivery, error):
    if superseded(self.ctx, delivery.trace_id):
        self.wake_superseded()
        return
    cancel_delayed_ack(self.ctx, delivery.trace_id)
    await self._terminate(delivery, "failed", error)


def failure_note(ctx, delivery):
    primary = ctx.nodes.director()
    if delivery.node_id == primary.id:
        return None
    failed = ctx.store.nodes.get(delivery.node_id)
    # 主任分身没处理完的事交主任兜底；经理和发言人的交给该场所所在的主任分道。
    director = primary if failed and failed.kind == "director" else ctx.nodes.director_for(delivery.reply_place)
    if delivery.node_id == director.id:
        return None
    id = "dlv_" + str(ULID.from_bytes(hashlib.sha256(delivery.id.encode()).digest()[:16]))
    return Delivery(id=id, trace_id=delivery.trace_id, node_id=director.id, events=[],
        expect="note", origin_dlv_id=delivery.id, person=delivery.person, reply_place=delivery.reply_place,
        facts={"failed_delivery": delivery.id, "message": FAILURE_NOTE_MESSAGE})


FAILURE_NOTE_MESSAGE = (
    "这条消息原本由其他部门处理，没处理完。先用 context.messages 看原消息后来有没有人回："
    "本人已经回了或不需要补，就以不需要动作收尾，不用告诉本人；需要补就直接替他回原对话，"
    "或者用一句人话告诉本人哪位在哪儿问了什么。")


def _origin_events(ctx, delivery):
    seen = set()
    while delivery is not None and delivery.id not in seen:
        seen.add(delivery.id)
        if delivery.events:
            return delivery.events
        delivery = ctx.store.deliveries.get(delivery.origin_dlv_id) if delivery.origin_dlv_id else None
    return []


def _origin_worker_report(ctx, delivery):
    seen = set()
    while delivery is not None and delivery.id not in seen:
        seen.add(delivery.id)
        facts = delivery.facts or {}
        if facts.get("type") == "worker_report":
            return facts
        delivery = ctx.store.deliveries.get(delivery.origin_dlv_id) if delivery.origin_dlv_id else None
    return None


def owner_failure_text(ctx, delivery) -> str | None:
    """Tell the owner which message or worker report was dropped, or None for internal events."""
    from hypo_agent.shared.events import text_of

    if facts := _origin_worker_report(ctx, delivery):
        report = facts.get("task_report") or {}
        task = ctx.store.tasks.get(facts.get("tsk_id") or "")
        if task:
            summary = " ".join(str(report.get("summary") or "").split())
            return (f"后台任务「{task.title}」的结果我没转告完" + (f"：{summary}" if summary else "") + "。"
                    "需要的话我可以再整理一次。")
    events = [event for event in _origin_events(ctx, delivery) if event.kind == "message" and not event.from_self]
    if not events:
        return None
    last = events[-1]
    who = ctx.switchboard.speaker_display(last) or "有人"
    place = last.place.title if last.place and last.place.kind == "group" and last.place.title else ""
    where = f"在「{place}」" if place else "私聊你"
    said = " ".join(text_of(events).split())
    said = f"：{said}" + ("" if said.endswith(("。", "！", "？", "!", "?", "…")) else "。") if said else "。"
    return f"{who}{where}的消息我没处理完，可能漏回了{said}需要的话你直接回，或者告诉我怎么回。"


def _handled_delivery(ctx, delivery):
    # Handoffs and Gate ask notes both record the originating delivery.
    if ctx.store.deliveries.list(origin_dlv_id=delivery.id, limit=1):
        return True
    note = delivery.expect == "note"
    from hypo_agent.gate.policy import is_owner_target
    sends = ctx.store.sends.list(dlv_id=delivery.id, status_in=("sent", "dry_run"), limit=None)
    if any(is_owner_target(ctx, send.target) for send in sends):
        return True
    # An answer or task update can affect a record opened under a different trace.
    handled = ctx.store.db.execute("""
        SELECT 1 FROM journal
        WHERE json_extract(data, '$.refs.dlv_id') = :dlv_id AND json_extract(data, '$.outcome') = 'ok'
          AND (
            json_extract(data, '$.detail.tool_name') IN ('task.open', 'worker.spawn')
            OR (json_extract(data, '$.detail.tool_name') = 'ask.answer'
                AND (:note OR json_extract(data, '$.detail.result.ask.status') = 'answered'))
            OR (NOT :note AND json_extract(data, '$.detail.tool_name') IN ('task.update', 'task.close'))
        )
        LIMIT 1
        """, {"dlv_id": delivery.id, "note": note}).fetchone()
    if handled or note:
        return handled is not None
    # Older worker tasks may lack the origin marker. In that case only a running
    # executor task for this delivery's node and trace counts as handled.
    if ctx.store.db.execute("""
        SELECT 1 FROM tasks t LEFT JOIN meta m ON m.key = 'worker:meta:' || t.id
        WHERE json_extract(t.data, '$.trace_id') = ?
          AND json_extract(t.data, '$.owner_node') = ?
          AND json_extract(t.data, '$.status') = 'running'
          AND json_type(t.data, '$.executor') = 'object' AND m.key IS NULL
        LIMIT 1
        """, (delivery.trace_id, delivery.node_id)).fetchone():
        return True
    return ctx.store.db.execute("""
        SELECT 1 FROM meta
        WHERE key GLOB 'worker:meta:*' AND json_extract(value, '$.origin_dlv_id') = ?
        LIMIT 1
        """, (delivery.id,)).fetchone() is not None


async def _notify(self, delivery):
    if (delivery.facts or {}).get("type") == "followup_due" or any(
            event.kind == "timer" and (event.payload or {}).get("type") == "idle_window"
            for event in _origin_events(self.ctx, delivery)):
        # 内部定时任务失败已随派送落库，不向本人发送漏回消息的通知。
        return
    if reply := self.ctx.inbox.owner_reply_for_delivery(delivery):
        self.ctx.inbox.log_owner_already_replied(delivery.trace_id, reply, dlv_id=delivery.id)
        return
    note = failure_note(self.ctx, delivery)
    if note:
        await self.deliver(note)
        return
    if _handled_delivery(self.ctx, delivery):
        return
    text = owner_failure_text(self.ctx, delivery)
    if not text:
        origin_events = _origin_events(self.ctx, delivery)
        self.ctx.log(
            delivery.trace_id, "D4", "error", "内部事件派送失败，跳过发送漏回提醒",
            outcome="skipped",
            refs={"dlv_id": delivery.id, "node_id": delivery.node_id},
            detail={
                "reason": "no_owner_failure_text",
                "fact_type": (delivery.facts or {}).get("type"),
                "event_types": [t for event in origin_events if (t := (event.payload or {}).get("type"))],
                "event_kinds": [event.kind for event in origin_events],
            },
        )
        return
    # 主任自己的派送失败时没人兜底，用一句人话告诉本人。
    notify = getattr(self.ctx.gate, "notify_owner", None)
    if notify:
        await notify("info", text, trace_id=delivery.trace_id)
