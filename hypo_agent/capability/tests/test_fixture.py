import pytest
from hypo_agent.schema import CapCall, new_id


@pytest.mark.asyncio
async def test_fixture_write_deduplicates_call(ctx, active_delivery):
    node, delivery = active_delivery
    call = CapCall(id=new_id("cap"), trace_id=delivery.trace_id, dlv_id=delivery.id,
        from_node=node.id, capability_id="booking.lessons.create", args={"at": "周三下午三点"}, status="received")
    first = await ctx.capability.call(call)
    second = await ctx.capability.call(call)
    assert first == second and first.status == "ok"
    assert len(ctx.store.cap_calls.list()) == 1
    assert first.result["cap_id"] == call.id
    assert ctx.capability.list("付款")[0].id == "payments.records.query"
