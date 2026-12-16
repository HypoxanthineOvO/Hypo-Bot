import pytest
from datetime import timedelta
from hypo_agent.schema import *
from hypo_agent.tools import Tools


class Interrupted(BaseException):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("result_gap", [False, True])
async def test_capability_ask_lookup_ignores_history_limit_on_call_and_replay(ctx, active_delivery, monkeypatch, result_gap):
    node, delivery = active_delivery
    for code in range(3):
        ctx.store.asks.put(Ask(id=new_id("ask"), code=code + 1, trace_id="system", from_node="core",
            question="历史请示", context=AskContext(who="助手", where="测试", quote="历史", guess="已结束"),
            options=["同意", "拒绝"], urgency="now", status="answered",
            answer=Answer(choice="拒绝", via="console"), expires_at=ctx.now() + timedelta(hours=1)))
    cap = next(cap for cap in ctx.capability.list() if cap.id == "project.files.get")
    cap.gate = "ask"
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="lookup-after-history", name="capability.call",
        arguments={"capability_id": cap.id, "args": {"project": "gpu"}})
    original_list, original_save = ctx.store.asks.list, ctx.store.save_tool_result
    def bounded(*, limit=2, **kwargs):
        return original_list(limit=limit, **kwargs)
    def interrupted(*args):
        raise Interrupted()
    if result_gap:
        monkeypatch.setattr(ctx.store, "save_tool_result", interrupted)
        with pytest.raises(Interrupted):
            await ctx.tools.invoke(node.id, invocation)
        monkeypatch.setattr(ctx.store, "save_tool_result", original_save)
    monkeypatch.setattr(ctx.store.asks, "list", bounded)
    result = await Tools(ctx).invoke(node.id, invocation)
    assert result["status"] == "waiting_ask"
    ask = ctx.store.asks.require(result["ask_id"])
    assert ask.blocks.cap_id == ctx.tools.effect_id(f"{delivery.id}:{invocation.tool_call_id}", "cap")
    assert ask.code == 4 and len(original_list(limit=None)) == 4
    assert await Tools(ctx).invoke(node.id, invocation) == result
