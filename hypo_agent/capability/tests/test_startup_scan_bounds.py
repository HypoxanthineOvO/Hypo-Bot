import pytest
from hypo_agent.schema import CapCall, new_id


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["running", "unknown"])
async def test_startup_recovery_does_not_stop_at_repository_default_limit(ctx, active_delivery, monkeypatch, status):
    node, delivery = active_delivery
    calls = [CapCall(id=new_id("cap"), trace_id=delivery.trace_id, dlv_id=delivery.id,
        from_node=node.id, capability_id="booking.lessons.create", args={"at": f"第 {index} 天"},
        status=status) for index in range(3)]
    for call in calls:
        ctx.store.cap_calls.put(call)
    original = ctx.store.cap_calls.list
    def bounded(*, limit=2, **kwargs):
        return original(limit=limit, **kwargs)
    monkeypatch.setattr(ctx.store.cap_calls, "list", bounded)
    await ctx.capability.start()
    assert all(ctx.store.cap_calls.require(call.id).status == "ok" for call in calls)
