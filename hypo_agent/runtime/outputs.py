import logging
from time import perf_counter
from hypo_agent.realtime import superseded
from pydantic import ValidationError
from hypo_agent.schema import AgentError, Error, NO_REPLY_ANOMALY, SessionCursor, ToolInvocation, SessionOutputDetail
from .wording import spaced
from .context_inject import confirm_context, load_snapshot
from .invalid_tool import record_invalid_tool

log = logging.getLogger(__name__)


def check_reply(ctx, delivery):
    place = delivery.reply_place
    if delivery.optional_chime_in:
        submitted = delivery.submitted_at.isoformat() if delivery.submitted_at else None
        tool_failure = ctx.store.db.execute(
            "SELECT 1 FROM journal WHERE json_extract(data,'$.trace_id')=? AND json_extract(data,'$.refs.dlv_id')=? "
            "AND json_extract(data,'$.action')='tool_call' "
            "AND (? IS NULL OR julianday(json_extract(data,'$.at')) >= julianday(?)) "
            "AND (json_extract(data,'$.detail.error.code') IS NOT NULL "
            "OR json_extract(data,'$.detail.result.status') IN ('failed','unknown','denied','blocked')) LIMIT 1",
            (delivery.trace_id, delivery.id, submitted, submitted)).fetchone()
        if tool_failure:
            delivery.status = "failed"
            delivery.last_error = Error(code="internal", message="主动插话工具执行失败")
            return "主动插话工具执行失败"
        if not ctx.store.sends.list(dlv_id=delivery.id, status_in=("sent", "dry_run"), limit=1):
            return "主动插话机会已处理，本轮保持静默"
        return
    if delivery.expect != "reply" or not place or place.startswith("comms:"):
        return
    sends = ctx.store.sends.list(dlv_id=delivery.id, limit=None)
    for send in sends:
        if (send.kind not in ("say", "file") or not send.content
                or send.id.startswith(("snd_ack_", "snd_commentary_", "snd_auto_sticker_"))):
            continue
        route = ctx.store.get_send_route(send.id)
        try:
            destinations = [route] if route else ctx.gate.resolve_target(send)
        except AgentError:
            continue
        if any(ctx.inbox.same_conversation(place, destination) for destination in destinations):
            return
    if reply := ctx.inbox.owner_reply_for_delivery(delivery):
        ctx.inbox.log_owner_already_replied(delivery.trace_id, reply, dlv_id=delivery.id)
        return
    delivery.status = "failed"
    delivery.last_error = Error(code="internal", message=NO_REPLY_ANOMALY)
    log.error("%s trace_id=%s dlv_id=%s", NO_REPLY_ANOMALY, delivery.trace_id, delivery.id)
    ctx.log(delivery.trace_id, "D4", "error", "异常未回（原会话没有发送申请）", outcome="failed",
            refs={"dlv_id": delivery.id, "node_id": delivery.node_id},
            detail={"reason": NO_REPLY_ANOMALY})
    return "异常未回（原会话没有发送申请）"


def output_summary(event):
    if event.type == "turn_end":
        return "会话处理完这次派送"
    if event.type == "error":
        if event.data.get('reason') == 'step_limit':
            return '会话超过派送步数上限'
        return "会话报告执行失败"
    if event.type == "tool_call":
        return "收到无法归属到当前派送的工具调用，未执行"
    text = event.data.get("text")
    return spaced(text.strip()) if isinstance(text, str) and text.strip() else None


def output_detail(runtime, event):
    text = event.data.get("text")
    return SessionOutputDetail(type=event.type, seq=event.seq, impl=runtime.impl, backend=runtime.backend_name,
        text=text if isinstance(text, str) else None).model_dump(mode="json")


def _finish_reports(runtime, delivery):
    # 其他回告在模型成功结束前保持排队，失败或取消时仍可独立处理。
    if (delivery.facts or {}).get("type") != "worker_report":
        return set()
    ctx = runtime.ctx
    snapshot = load_snapshot(ctx.store, delivery.id) or {}
    reports = snapshot.get("delivery_facts", {}).get("worker_reports", [])
    traces = set()
    for row in reports[1:]:
        note = ctx.store.deliveries.get(row["dlv_id"])
        if (not note or note.status != "queued" or note.node_id != delivery.node_id
                or note.trace_id != row["trace_id"] or superseded(ctx, note.trace_id)):
            continue
        note.status, note.finished_at = "finished", delivery.finished_at
        note.submitted_at = delivery.submitted_at
        note.attempts += 1
        runtime._finish(note)
        traces.add(note.trace_id)
    return traces


async def _consume(self, ref, node_id):
    ctx = self.ctx
    cursor = ctx.store.session_cursors.get(ref) or SessionCursor(id=ref)
    consumed = 0
    async for event in self.events(ref, cursor.seq):
        if event.seq <= cursor.seq:
            continue
        delivery = ctx.store.deliveries.get(event.dlv_id) if event.dlv_id else None
        if delivery and (delivery.node_id != node_id or event.session_ref != ref):
            delivery = None
        if delivery and superseded(ctx, delivery.trace_id):
            cursor.seq = event.seq
            ctx.store.session_cursors.put(cursor)
            continue
        trace = delivery.trace_id if delivery else "system"
        capped = event.type == 'error' and event.data.get('reason') == 'step_limit'
        retry_interrupted = (
            event.type == "error" and event.data.get("reason") == "interrupted"
            and delivery and delivery.status == "submitted"
            and await self.has_delivery(ref, delivery.id) == "interrupted"
        )
        if capped and delivery and delivery.status == 'submitted':
            # Save the cancellation fence before advancing past this synthetic terminal.
            await self._failed(delivery, Error(code='timeout', message='这次派送超过会话步数上限'))
        if event.type == "tool_call" and delivery and self.tools_via == "events":
            started_at, clock = ctx.now(), perf_counter()
            try:
                result = await ctx.tools.invoke(node_id, ToolInvocation(dlv_id=event.dlv_id, **event.data))
            except (AgentError, ValidationError) as exc:
                if isinstance(exc, AgentError) and exc.error.retryable:
                    # 不推进游标，也不把暂时不可用当成工具结果交给下一步骤。
                    raise
                result = (exc.error.model_dump() if isinstance(exc, AgentError) else
                          {"code": "invalid_request", "message": "会话工具调用格式不正确"})
                # 工具服务保存结果并记账；格式不合法的调用另外记一条拒绝记录。
                if isinstance(exc, ValidationError):
                    record_invalid_tool(ctx, delivery, event, node_id, result, started_at, clock)
            record = getattr(self.backend, "record_tool_result", None)
            if record:
                record(ref, delivery.id, event.data.get("tool_call_id"), result)
        comms_turn = delivery and delivery.status == "submitted" and (delivery.reply_place or "").startswith("comms:inq_")
        if comms_turn and event.type == "turn_end":
            from .execution import ask_pending
            if (not any(ask_pending(ctx, ask) for ask in ctx.store.asks.list(trace_id=trace, limit=None))
                    and not ctx.store.tasks.list(trace_id=trace, status_in=("running", "waiting_owner", "waiting_other"),
                                                 limit=1)):
                await ctx.comms.finish_director_text(delivery)
        with ctx.store.transaction():
            if comms_turn:
                ctx.comms.stage_director_text(delivery, event)
            turn_ended = delivery and delivery.status == "submitted" and event.type == "turn_end"
            reply_summary = None
            if turn_ended:
                delivery.finished_at = ctx.now()
                reply_summary = check_reply(ctx, delivery)
                if delivery.status == "submitted":
                    delivery.status = "finished"
                # 只有真正处理完（含应答核对）的派送才推进上下文水位；漏回、报错、超时、中断的下轮仍会重带。
                if delivery.status == "finished":
                    confirm_context(ctx.store, delivery.id, ref)
            if event.type != "tool_call" or delivery is None or self.tools_via == "mcp":
                summary = ("重启中断了消息回复，已重新排队" if retry_interrupted else
                           "会话记录了一次工具调用，执行交给工具连接"
                           if event.type == "tool_call" and delivery else reply_summary or output_summary(event))
                if summary:
                    ctx.log(trace, self.activity_module(node_id, delivery), "session_output", summary,
                            outcome="failed" if turn_ended and delivery.status == "failed" else "ok",
                            detail=output_detail(self, event),
                            refs={"dlv_id": event.dlv_id, "node_id": node_id})
            report_traces = set()
            if turn_ended:
                self._finish(delivery)
                if delivery.status == "finished":
                    report_traces = _finish_reports(self, delivery)
            if retry_interrupted:
                delivery.status, delivery.submitted_at = "queued", None
                ctx.store.deliveries.put(delivery)
            cursor.seq = event.seq
            ctx.store.session_cursors.put(cursor)
            consumed += 1
        if delivery and event.type == "turn_end" and (turn_ended or delivery.status == "finished"):
            await self.settle_batch(delivery.trace_id)
            for report_trace in report_traces - {delivery.trace_id}:
                await self.settle_batch(report_trace)
        if delivery and delivery.status == "submitted" and event.type == "error" and not capped:
            await self._failed(delivery, Error(code="internal", message="会话报告执行失败"))
    return consumed
