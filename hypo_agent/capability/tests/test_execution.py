import asyncio
from unittest.mock import AsyncMock
import pytest
from hypo_agent.schema import AgentError, CapCall, new_id


def make_call(active_delivery, capability_id="booking.lessons.create"):
    node, delivery = active_delivery
    return CapCall(id=new_id("cap"), trace_id=delivery.trace_id, dlv_id=delivery.id,
        from_node=node.id, capability_id=capability_id, args={"at": "周三下午三点"}, status="received")


@pytest.mark.asyncio
async def test_three_steps_and_concurrent_idempotency(ctx, active_delivery, monkeypatch):
    call = make_call(active_delivery)
    original = ctx.capability.transport.call
    executions = []

    async def execute(cap, cap_id, args):
        assert ctx.store.cap_calls.require(cap_id).status == "running"
        assert not ctx.store.db.in_transaction
        executions.append(cap_id)
        await asyncio.sleep(0)
        return await original(cap, cap_id, args)

    monkeypatch.setattr(ctx.capability.transport, "call", execute)
    first, second = await asyncio.gather(ctx.capability.call(call), ctx.capability.call(call))
    assert first == second and executions == [call.id]
    entries = ctx.store.journal.list(trace_id=call.trace_id)
    assert [e.detail["status"] for e in entries if e.module == "X1" and e.outcome != "skipped" and "status" in e.detail] == ["received", "running", "ok"]
    assert any(e.outcome == "skipped" for e in entries)
    with pytest.raises(AgentError, match="内容不一致"):
        await ctx.capability.call(call.model_copy(update={"args": {"at": "其他时间"}}))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["waiting_ask", "denied", "ok"])
async def test_gate_short_circuits(ctx, active_delivery, monkeypatch, status):
    async def gate(call, cap):
        call.status = status
        if status == "ok":
            call.result = {"dry_run": True}
        return call

    monkeypatch.setattr(ctx.gate, "check_capability", gate)
    transport = AsyncMock()
    monkeypatch.setattr(ctx.capability.transport, "call", transport)
    result = await ctx.capability.call(make_call(active_delivery))
    assert result.status == status
    transport.assert_not_called()
    assert (await ctx.capability.query(result.id)) == result


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [False, True])
async def test_resume_uses_original_arguments(ctx, active_delivery, approved):
    call = make_call(active_delivery)
    call.status = "waiting_ask"
    ctx.store.cap_calls.put(call)
    result = await ctx.capability.resume(call.id, approved)
    assert result.status == ("ok" if approved else "denied")
    assert result.args == call.args
    assert await ctx.capability.resume(call.id, approved) == result
    if approved:
        assert result.result["args"] == call.args
    else:
        assert await ctx.capability.transport.query(call.id) is None


@pytest.mark.asyncio
async def test_gate_received_is_not_permission(ctx, active_delivery, monkeypatch):
    async def untouched(call, cap):
        return call
    monkeypatch.setattr(ctx.gate, "check_capability", untouched)
    execute = AsyncMock()
    monkeypatch.setattr(ctx.capability.transport, "call", execute)
    with pytest.raises(AgentError, match="没有给出可执行状态"):
        await ctx.capability.call(make_call(active_delivery))
    execute.assert_not_called()
