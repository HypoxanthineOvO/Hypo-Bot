import hashlib
import json
import pytest
from hypo_agent.schema import AgentError, ToolInvocation


def last_step(ctx, trace_id):
    return [entry for entry in ctx.store.journal.list(trace_id=trace_id)
            if entry.action == "tool_call"][-1]


def plain(entry):
    assert all(word not in entry.summary for word in ("重放", "intent", "工具效果"))


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["outbox.send", "capability.call"])
async def test_inflight_error_keeps_technical_payload_but_logs_plain_summary(ctx, active_delivery, monkeypatch, name):
    node, delivery = active_delivery
    async def inflight(item):
        item.status = "unknown"
        repository = ctx.store.sends if name == "outbox.send" else ctx.store.cap_calls
        return repository.put(item)
    if name == "outbox.send":
        monkeypatch.setattr(ctx.gate, "submit", inflight)
        arguments = {"target": {"owner_tier": "info"}, "content": []}
    else:
        monkeypatch.setattr(ctx.capability, "call", inflight)
        arguments = {"capability_id": "project.files.get"}
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id="pending-wording", name=name, arguments=arguments)
    with pytest.raises(AgentError) as error:
        await ctx.tools.invoke(node.id, call)
    assert error.value.error.retryable and "重放" in error.value.error.message
    entry = last_step(ctx, delivery.trace_id)
    plain(entry)
    assert "结果还在核对" in entry.summary and "自动接着做" in entry.summary
    assert "未执行" not in entry.summary
    assert entry.detail["result"]["error"] == error.value.error.message


@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments,phrase", [
    ("capability.call", {"capability_id": "project.files.get"}, "暂时没有收到结果"),
    ("task.open", {"title": "任务", "brief": "测试"}, "修改已撤回")])
async def test_interrupted_processing_summary_describes_what_happened(ctx, active_delivery, monkeypatch, name, arguments, phrase):
    node, delivery = active_delivery
    async def interrupted(*args):
        raise RuntimeError("模拟尚未取得结果")
    monkeypatch.setattr(ctx.tools, "dispatch", interrupted)
    with pytest.raises(AgentError):
        await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id,
            tool_call_id="interrupted-wording", name=name, arguments=arguments))
    entry = last_step(ctx, delivery.trace_id)
    plain(entry)
    assert phrase in entry.summary


@pytest.mark.asyncio
async def test_cached_legacy_error_says_the_director_is_checking_the_previous_result(ctx, active_delivery):
    node, delivery = active_delivery
    args = {"draft": {"name": "待核对的人物"}, "reason": "一次早先的调整"}
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id="old-wording", name="people.propose", arguments=args)
    fingerprint = hashlib.sha256(json.dumps({"name": call.name, "arguments": args}, sort_keys=True).encode()).hexdigest()
    ctx.store.db.execute("INSERT INTO meta VALUES(?,?)", (f"tool_intent:{delivery.id}:{call.tool_call_id}", fingerprint))
    async def queued(note):
        return note
    ctx.runtime.deliver = queued
    for _ in range(2):
        with pytest.raises(AgentError) as error:
            await ctx.tools.invoke(node.id, call)
        assert "旧版工具调用" in error.value.error.message
        entry = last_step(ctx, delivery.trace_id)
        plain(entry)
        assert "上次处理的结果暂时查不到" in entry.summary and "已交主任核对" in entry.summary
        assert "未执行" not in entry.summary
    notes = [item for item in ctx.store.deliveries.list() if item.expect == "note"]
    assert len(notes) == 1 and "工具调用" not in notes[0].facts["message"]


@pytest.mark.asyncio
async def test_saved_ask_with_failed_notice_explains_that_it_will_be_sent_again(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    async def failed(*args):
        raise AgentError("unavailable", "测试通知未送达", True)
    monkeypatch.setattr(ctx.gate, "send_ask_notice", failed)
    result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id,
        tool_call_id="notice-wording", name="ask.owner", arguments={"question": "是否继续？",
            "context": {"who": "助手", "where": "测试", "quote": "待办", "guess": "需决定"},
            "options": ["同意", "拒绝"]}))
    assert ctx.store.asks.require(result["ask_id"]).status == "open"
    entry = [entry for entry in ctx.store.journal.list(trace_id=delivery.trace_id) if entry.module == "E2"][-1]
    assert "通知还没送达" in entry.summary and "稍后会再发送" in entry.summary


@pytest.mark.asyncio
async def test_conflicting_retry_summary_explains_the_difference_without_internal_key_terms(ctx, active_delivery):
    node, delivery = active_delivery
    first = ToolInvocation(dlv_id=delivery.id, tool_call_id="conflict-wording", name="task.open",
        arguments={"title": "原来的任务", "brief": "测试"})
    await ctx.tools.invoke(node.id, first)
    changed = first.model_copy(update={"arguments": {"title": "另一件任务", "brief": "测试"}})
    with pytest.raises(AgentError) as error:
        await ctx.tools.invoke(node.id, changed)
    assert "幂等键" in error.value.error.message
    entry = last_step(ctx, delivery.trace_id)
    plain(entry)
    assert "与上次记录的不一致" in entry.summary and "暂停处理" in entry.summary
    assert "幂等键" not in entry.summary
