import pytest
from unittest.mock import AsyncMock
from hypo_agent.schema import *
from hypo_agent.gate.tests.test_recipient_v15 import group_context, delivery, request


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["failed", "cancelled"])
@pytest.mark.parametrize("kind", ["send", "capability"])
async def test_failed_delivery_closes_only_its_blocking_asks_and_late_approval_has_no_effect(group_context, terminal, kind):
    ctx, node = group_context
    ctx.runtime.deliver = AsyncMock(side_effect=lambda item: item)
    ctx.runtime.settle_batch = AsyncMock(return_value=None)
    ctx.outbound.send = AsyncMock(wraps=ctx.outbound.send)
    ctx.capability.transport.call = AsyncMock(wraps=ctx.capability.transport.call)
    hook = AsyncMock()
    ctx.ask_hooks.append(hook)
    origin = delivery(ctx, node)
    if kind == "send":
        blocked = await ctx.gate.submit(request(node, origin))
        ask = ctx.gate.blocking_ask("snd_id", blocked.id)
    else:
        cap = next(cap for cap in ctx.capability.list() if cap.id == "project.sessions.recent")
        cap.gate = "ask"
        blocked = await ctx.capability.call(CapCall(id=new_id("cap"), trace_id=origin.trace_id,
            dlv_id=origin.id, from_node=node.id, capability_id=cap.id, args={}, status="received"))
        ask = ctx.gate.blocking_ask("cap_id", blocked.id)
    free = await ctx.gate.ask(origin.trace_id, node.id, AskOwnerArgs(question="一个普通问题", options=["是", "否"],
        context=AskContext(who="助手", where="项目", quote="待办", guess="等答复")), notify=False)
    other = delivery(ctx, node)
    other.trace_id = origin.trace_id
    ctx.store.deliveries.put(other)
    other_send = await ctx.gate.submit(request(node, other))
    origin.status = terminal
    ctx.store.deliveries.put(origin)
    before_sends = ctx.outbound.send.await_count
    await ctx.gate.close_delivery_asks(origin.id, "这次处理超过时限")
    closed = ctx.store.asks.require(ask.id)
    assert closed.status == "expired" and closed.answer is None
    assert ctx.store.asks.require(free.id).status == "open"
    assert ctx.store.asks.require(other_send.verdict.ask_id).status == "open"
    repository = ctx.store.sends if kind == "send" else ctx.store.cap_calls
    assert repository.require(blocked.id).status == ("blocked" if kind == "send" else "denied")
    hook.assert_awaited_once()
    ctx.runtime.deliver.assert_not_awaited()
    ctx.runtime.settle_batch.assert_awaited_once_with(origin.trace_id)
    count = len(ctx.store.journal.list())
    await ctx.gate.close_delivery_asks(origin.id, "重复关闭")
    for via in ("chat", "console"):
        with pytest.raises(AgentError) as exc:
            await ctx.gate.answer(ask.id, "同意", None, via)
        assert exc.value.error.code == "forbidden" and "关闭" in exc.value.error.message
    assert len(ctx.store.journal.list()) == count
    assert ctx.outbound.send.await_count == before_sends
    ctx.capability.transport.call.assert_not_awaited()
    assert any(f"请示 #{ask.code}" in entry.summary and "随之关闭" in entry.summary
               for entry in ctx.store.journal.list())


@pytest.mark.asyncio
async def test_finished_delivery_keeps_its_ask_open_and_approval_still_sends(group_context):
    ctx, node = group_context
    ctx.runtime.deliver = AsyncMock(side_effect=lambda item: item)
    ctx.runtime.settle_batch = AsyncMock(return_value=None)
    origin = delivery(ctx, node)
    pending = await ctx.gate.submit(request(node, origin))
    ask = ctx.gate.blocking_ask("snd_id", pending.id)
    await ctx.gate.close_delivery_asks(origin.id, "正常结束不关闭")
    assert ctx.store.asks.require(ask.id).status == "open"
    await ctx.gate.answer(ask.id, "同意", None, "console")
    assert ctx.store.sends.require(pending.id).status == "sent"
    assert ctx.runtime.deliver.await_count == 1
