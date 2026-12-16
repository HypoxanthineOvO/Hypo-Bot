import asyncio
import json
import pytest
from hypo_agent.schema import *
from hypo_agent.store import Store
from hypo_agent.gate import build as build_gate
from hypo_agent.capability import Capabilities
from hypo_agent.runtime import Runtime
from hypo_agent.tools import Tools


class Interrupted(BaseException):
    """在准确持久化断点模拟进程退出。"""


async def restart(ctx):
    await ctx.runtime.stop()
    path = ctx.store.path
    ctx.store.close()
    ctx.store = Store(path)
    ctx.config.store = ctx.store
    ctx.gate, ctx.capability = build_gate(ctx), Capabilities(ctx)
    ctx.runtime, ctx.tools = Runtime(ctx), Tools(ctx)


async def prepare(ctx, node, delivery, kind, monkeypatch):
    cap = next(cap for cap in ctx.capability.list() if cap.id == "project.files.get")
    cap.gate = "ask" if kind == "cap_waiting" else "free"
    first = {"name": "capability.call", "arguments": {"capability_id": cap.id, "args": {"project": "gpu"}}}
    if kind == "send_waiting":
        first = {"name": "outbox.send", "arguments": {"target": {"place": "sim_qq:project-group"},
            "content": [{"type": "text", "text": "需要授权的回复"}]}}
    steps = [{"type": "tool_call", "data": first}, {"type": "tool_call", "data": {
        "name": "task.open", "arguments": {"title": "后续脚本已继续", "brief": "证明恢复者推进了工具结果"}}}]
    ctx.runtime.backend.script = lambda node, item: steps if item.id == delivery.id else []
    ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    node.session_ref = ref
    ctx.store.nodes.put(node)
    await ctx.runtime.submit(ref, delivery)
    transport = type(ctx.capability.transport)
    original_call, effects = transport.call, []
    async def tracked(self, capability, cap_id, args):
        effects.append(cap_id)
        return await original_call(self, capability, cap_id, args)
    monkeypatch.setattr(transport, "call", tracked)
    return ref, effects


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cap_received", "cap_waiting", "send_waiting"])
@pytest.mark.parametrize("recovery", ["startup", "replay"])
async def test_real_recovery_advances_pre_effect_checkpoint_and_next_script(ctx, active_delivery, adapter_mock,
                                                                          monkeypatch, kind, recovery):
    node, delivery = active_delivery
    # This script resumes a task without promising a reply to the original console conversation.
    delivery.expect = "task"
    ctx.store.deliveries.put(delivery)
    ref, effects = await prepare(ctx, node, delivery, kind, monkeypatch)
    original_put = ctx.store.asks.put
    async def halt_check(*args):
        raise Interrupted()
    def halt_ask(ask, *args):
        if ask.blocks:
            raise Interrupted()
        return original_put(ask, *args)
    if kind == "cap_received":
        ctx.gate.check_capability = halt_check
    else:
        ctx.store.asks.put = halt_ask
    try:
        with pytest.raises(Interrupted):
            await ctx.runtime._consume(ref, node.id)
        assert not effects and not ctx.store.asks.list() and not adapter_mock.sent
        assert ctx.store.db.execute("SELECT 1 FROM tool_results").fetchone() is None
        repository = ctx.store.sends if kind == "send_waiting" else ctx.store.cap_calls
        assert repository.list()[0].status == "received"
        await restart(ctx)
        if recovery == "startup":
            await ctx.capability.start()
            await ctx.gate.resume_requests()
        await ctx.runtime._consume(ref, node.id)
        result = ctx.runtime.backend.sessions[ref]["tool_results"][delivery.id]["0"]
        assert result["status"] == ("ok" if kind == "cap_received" else "waiting_ask")
        assert ctx.store.deliveries.require(delivery.id).status == "finished"
        assert len(ctx.store.tasks.list()) == 1
        if kind != "cap_received":
            ask = ctx.store.asks.list()[0]
            assert len(ctx.store.asks.list()) == 1
            if kind == "cap_waiting":
                assert result["ask_id"] == ask.id
            await ctx.gate.answer(ask.id, "同意", None, "console")
            await asyncio.gather(*ctx.runtime.workers.values())
            await ctx.gate.answer(ask.id, "同意", None, "console")
        else:
            assert ctx.store.files.require(result["data"]["files"][0]["id"])
            assert not ctx.store.asks.list()
        if kind == "send_waiting":
            send_id = ctx.tools.effect_id(f"{delivery.id}:step-0", "snd")
            assert ctx.store.sends.require(send_id).status == "sent"
            sent = [request for request in adapter_mock.requests if request.method == "POST"
                    and json.loads(request.content).get("snd_id") == send_id]
            assert len(sent) == 1 and not effects
        else:
            assert len(effects) == 1 and len(ctx.store.files.list()) == 1
            assert ctx.store.cap_calls.require(effects[0]).status == "ok"
            assert any(entry.module == "E1" and entry.refs.cap_id == effects[0]
                       for entry in ctx.store.journal.list())
        await ctx.runtime._consume(ref, node.id)
        assert len(ctx.store.tasks.list()) == 1
    finally:
        await ctx.runtime.stop()
