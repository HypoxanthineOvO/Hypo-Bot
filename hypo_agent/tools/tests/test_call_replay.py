import asyncio
import pytest
from hypo_agent.schema import *
from hypo_agent.tools import build


@pytest.mark.asyncio
async def test_concurrent_and_restart_replay_returns_saved_result(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="concurrent", name="task.open",
        arguments={"title": "只登记一次", "brief": "并发重复调用"})
    original = ctx.tools.dispatch
    calls = []
    async def delayed(*args):
        calls.append(True)
        await asyncio.sleep(.01)
        return await original(*args)
    monkeypatch.setattr(ctx.tools, "dispatch", delayed)
    results = await asyncio.gather(*(ctx.tools.invoke(node.id, invocation) for _ in range(5)))
    assert all(result == results[0] for result in results)
    assert len(calls) == 1 and len(ctx.store.tasks.list()) == 1
    restarted = build(ctx)
    assert await restarted.invoke(node.id, invocation) == results[0]
    entries = [e for e in ctx.store.journal.list() if e.action == "tool_call"]
    assert len(entries) == 6
    assert all("task.open" not in entry.summary for entry in entries)
    assert entries[0].detail["arguments"] == invocation.arguments
    assert entries[0].detail["result"] == results[0]


@pytest.mark.asyncio
async def test_failed_call_result_is_saved(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="failure", name="capability.list",
                                arguments={})
    calls = []
    async def failing(*args):
        calls.append(True)
        raise AgentError("forbidden", "这项能力不可使用")
    monkeypatch.setattr(ctx.tools, "dispatch", failing)
    for _ in range(2):
        with pytest.raises(AgentError) as exc:
            await ctx.tools.invoke(node.id, invocation)
        assert exc.value.error.code == "forbidden"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_caller_cannot_impersonate_another_node(ctx, active_delivery):
    node, delivery = active_delivery
    other = NodeCard(id="nd_other", name="另一个节点", kind="manager", scope="测试")
    ctx.store.nodes.put(other)
    with pytest.raises(AgentError) as exc:
        await ctx.tools.invoke(other.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="spoof",
                                                      name="capability.list", arguments={}))
    assert exc.value.error.code == "forbidden"
