import asyncio
import pytest
from hypo_agent.schema import AgentError, ToolInvocation


@pytest.mark.asyncio
async def test_blocked_call_keeps_start_time_and_retry_is_explicit(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    started = ctx.now()
    checks = []
    async def rejected(*args):
        await asyncio.sleep(.015)
        checks.append(ctx.log(delivery.trace_id, "E1", "gate", "检查后拒绝这次调用", outcome="blocked"))
        raise AgentError("forbidden", "这次调用没有获准")
    monkeypatch.setattr(ctx.tools, "dispatch", rejected)
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id="blocked-time", name="capability.call",
                         arguments={"capability_id": "project.sessions.recent"})
    with pytest.raises(AgentError):
        await ctx.tools.invoke(node.id, call)
    entries = sorted(ctx.store.journal.list(trace_id=delivery.trace_id), key=lambda item: (item.at, item.id))
    first = next(item for item in entries if item.action == "tool_call")
    assert started <= first.at <= checks[0].at
    assert first.duration_ms >= 15
    assert entries.index(first) < entries.index(checks[0])
    assert first.outcome == "blocked" and "调用能力：查询项目进展" in first.summary
    with pytest.raises(AgentError):
        await ctx.tools.invoke(node.id, call)
    calls = [item for item in ctx.store.journal.list(trace_id=delivery.trace_id) if item.action == "tool_call"]
    assert len(calls) == 2 and len(checks) == 1
    assert calls[-1].summary.startswith("重复的调用，返回上次的结果：")
    assert calls[-1].detail["duplicate"] and calls[-1].duration_ms >= 0
