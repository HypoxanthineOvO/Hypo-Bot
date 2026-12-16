from unittest.mock import AsyncMock
import pytest
from hypo_agent.schema import CapCall, new_id


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ok", "denied", "failed", "unknown"])
async def test_resume_keeps_terminal_call_untouched(ctx, active_delivery, monkeypatch, status):
    node, delivery = active_delivery
    call = CapCall(id=new_id("cap"), trace_id=delivery.trace_id, dlv_id=delivery.id,
        from_node=node.id, capability_id="booking.lessons.create", args={"at": "周三"},
        status=status, result={"dry_run": True} if status == "ok" else None)
    ctx.store.cap_calls.put(call)
    execute = AsyncMock()
    monkeypatch.setattr(ctx.capability.transport, "call", execute)
    before = ctx.store.cap_calls.require(call.id)
    assert await ctx.capability.resume(call.id, True) == before
    assert await ctx.capability.resume(call.id, False) == before
    assert ctx.store.cap_calls.require(call.id) == before
    execute.assert_not_called()
