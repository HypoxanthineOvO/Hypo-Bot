"""工具意图保存恢复地址；只在效果无法查询时交主任。"""
import json
from hypo_agent.schema import *

LOCAL_TOOLS = {"archive.search", "archive.write", "capability.list",
               "context.messages", "context.notices", "task.list",
               "task.open", "task.update", "task.close", "worker.spawn", "worker.inject", "route.handoff",
               "ask.owner", "people.propose", "node.propose", "grant.standing", "owner.delegation"}


def begin_intent(ctx, key, fingerprint, invocation, ids):
    meta_key = f"tool_intent:{key}"
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (meta_key,)).fetchone()
    if row:
        try:
            record = json.loads(row[0])
        except ValueError:
            record = {"fingerprint": row[0], "legacy": True}
        if not isinstance(record, dict):
            record = {"fingerprint": row[0], "legacy": True}
        if record["fingerprint"] != fingerprint:
            raise AgentError("duplicate", "同一幂等键的内容不一致")
    else:
        record = {"fingerprint": fingerprint, "version": 1, "legacy": False}
    record.setdefault("tool", invocation.name)
    # These calls do not need the original text for recovery. Worker steering is redacted at enqueue.
    skip_args = (invocation.name.startswith("issue.")
                 or invocation.name in ("commentary.say", "worker.inject", "grant.standing", "owner.delegation")
                 or (invocation.name == "capability.call"
                     and invocation.arguments.get("capability_id") == "mail.send"))
    if not skip_args:
        record.setdefault("arguments", invocation.arguments)
    record.setdefault("effects", ids)
    save_intent(ctx, key, record)
    return record


def save_intent(ctx, key, record):
    ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",
        (f"tool_intent:{key}", json.dumps(record, ensure_ascii=False)))


def recovery_summary(message):
    """流水账解释处理进度；给会话的错误仍保留原文。"""
    return {
        "工具效果还在恢复中，请稍后重放这次调用": "这一步的结果还在核对，确认后会自动接着做。",
        "工具执行暂未取得结果，请稍后重放": "这一步暂时没有收到结果，稍后会自动核对并接着做。",
        "这次旧版工具调用的结果无法确认，已交主任处理": "上次处理的结果暂时查不到，已交主任核对。",
        "本地工具执行失败，修改已回滚": "这一步没有完成，刚才的修改已撤回。",
        "同一幂等键的内容不一致": "这一步的内容与上次记录的不一致，已暂停处理。",
    }.get(message)


def pending():
    raise AgentError("unavailable", "工具效果还在恢复中，请稍后重放这次调用", True)


def outbox_result(request):
    reason = request.verdict.reason if request.verdict else "已处理"
    if request.status == "failed" and request.last_error:
        reason = request.last_error.message
    if request.status in ("approved", "sending"):
        reason = "已提交后台发送，尚未确认送达，无需重发"
    if request.status == "unknown":
        reason = "已提交给渠道发送，回执待后台核实，严禁重发或拆分重发"
    return OutboxSendResult(snd_id=request.id, status=request.status, reason=reason)


async def send_result(ctx, id, *, fresh=False):
    request = ctx.store.sends.get(id)
    if request is None:
        return None
    linked = ctx.store.db.execute("SELECT 1 FROM asks WHERE "
        "json_extract(data,'$.blocks.snd_id')=? LIMIT 1", (id,)).fetchone()
    if request.status == "received" or (request.status == "waiting_ask" and not linked):
        request = await ctx.gate.submit(request)
        fresh = True
    # A new attempt with a persisted route can return pending confirmation to the model.
    # Recovery of an unfinished tool call still waits for its original effect.
    if (fresh and request.status == "unknown" and request.attempts
            and ctx.store.get_send_route(request.id)):
        return outbox_result(request)
    # 派工确认按已提交返回。普通外发只有前台等待到期才返回待核实。
    if fresh and request.status in ("approved", "sending") and ctx.gate.send_in_flight(request.id):
        if ctx.outbound.foreground_expired(request):
            return outbox_result(request.model_copy(update={"status": "unknown"}))
        return outbox_result(request)
    if request.status in ("received", "approved", "sending", "unknown"):
        pending()
    return outbox_result(request)


def capability_ask(ctx, cap_id):
    row = ctx.store.db.execute("SELECT data FROM asks WHERE json_extract(data,'$.blocks.cap_id')=? "
        "ORDER BY rowid LIMIT 1", (cap_id,)).fetchone()
    return Ask.model_validate_json(row[0]) if row else None


async def capability_result(ctx, id):
    call = ctx.store.cap_calls.get(id)
    if call is None:
        return None
    if call.status == "received" or (call.status == "waiting_ask" and capability_ask(ctx, id) is None):
        call = await ctx.capability.call(call)
    if call.status in ("received", "running", "unknown"):
        pending()
    if call.status == "waiting_ask":
        ask = capability_ask(ctx, id)
        if ask is None:
            pending()
        return CapabilityCallResult(status="waiting_ask", ask_id=ask.id)
    if call.status != "ok":
        error = call.last_error or Error(code="forbidden", message="这项能力未获准执行")
        raise AgentError(error.code, error.message, error.retryable)
    return CapabilityCallResult(status="ok", data=call.result, labels=call.labels)


async def recover(self, key, record, delivery, *, fresh=False):
    name, ids = record["tool"], record["effects"]
    if name == "outbox.send":
        return await send_result(self.ctx, ids["snd_id"], fresh=fresh)
    if name == "capability.call":
        return await capability_result(self.ctx, ids["cap_id"])
    if name == "ask.answer":
        ask = self.ctx.store.asks.get(ids.get("ask_id") or record["arguments"]["ask_id"])
        return AskAnswerResult(ask=ask) if ask and ask.status != "open" else None
    if name == "ask.owner" and not record["legacy"]:
        ask = self.ctx.store.asks.get(ids["ask_id"])
        return AskOwnerResult(ask_id=ask.id) if ask else None
    if not record["legacy"] or name in ("archive.search", "archive.read", "capability.list"):
        return None
    return await recover_legacy(self, key, record, delivery)


async def recover_legacy(self, key, record, delivery):
    name, ids, ctx = record["tool"], record["effects"], self.ctx
    if name in ("task.open", "worker.spawn"):
        task = ctx.store.tasks.get(ids["tsk_id"])
        return (WorkerSpawnResult(tsk_id=task.id) if name == "worker.spawn" else TaskResult(task=task)) if task else None
    if name == "route.handoff":
        item = ctx.store.deliveries.get(ids["dlv_id"])
        return HandoffResult(dlv_id=item.id, node_id=item.node_id) if item else None
    if name in ("task.update", "task.close"):
        return None  # 覆写同一任务的指定状态没有第二个外部效果。
    note = Delivery(id=self.effect_id(key + ":unknown", "dlv"), trace_id=delivery.trace_id,
        node_id=ctx.nodes.director_for(delivery.reply_place).id, events=[], expect="note", origin_dlv_id=delivery.id,
        person=delivery.person, reply_place=delivery.reply_place, facts={
            "dlv_id": delivery.id, "tool_call_id": key.split(":", 1)[1],
            "message": "上次处理的结果暂时查不到，请核对后再决定怎么处理。"})
    with ctx.store.transaction():
        if not ctx.store.deliveries.get(note.id):
            ctx.store.deliveries.put(note)
        record["state"], record["unknown_note"] = "unknown", note.id
        save_intent(ctx, key, record)
    await ctx.runtime.deliver(note)
    raise AgentError("internal", "这次旧版工具调用的结果无法确认，已交主任处理")


async def send_notice(self, invocation, result, delivery):
    if invocation.name not in ("ask.owner", "people.propose", "node.propose", "archive.write"):
        return
    if invocation.name == "archive.write":
        if invocation.arguments.get("kind") != "guide":
            return
        if result.get("status") == "applied":
            from hypo_agent.archive.guide_proposals import enqueue_guide_notes
            effect_id = self.effect_id(f"{delivery.id}:{invocation.tool_call_id}", "ask")
            await enqueue_guide_notes(self.ctx, "guide_direct_notes:" + effect_id)
            return
    ask_id = result.get("ask_id")
    if not ask_id:
        return
    try:
        await self.ctx.gate.send_ask_notice(ask_id)
    except AgentError:
        self.ctx.log(delivery.trace_id, "E2", "ask", "请示已存下，通知还没送达，稍后会再发送。",
                     outcome="failed", refs={"ask_id": ask_id, "node_id": delivery.node_id})
