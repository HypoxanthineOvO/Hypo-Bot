import pytest
from hypo_agent.schema import CapCall, CapabilityDetail, new_id
from hypo_agent.capability.details import capability_detail


def new_call(active_delivery):
    node, delivery = active_delivery
    return CapCall(id=new_id("cap"), trace_id=delivery.trace_id, dlv_id=delivery.id,
        from_node=node.id, capability_id="booking.lessons.list", args={}, status="received")


@pytest.mark.asyncio
async def test_deleted_capability_keeps_saved_transport_identity(ctx, active_delivery):
    call = new_call(active_delivery)
    await ctx.capability.call(call)
    cap = ctx.capability.capability(call.capability_id)
    ctx.config.current.capabilities.capabilities.remove(cap)
    saved = ctx.store.cap_calls.require(call.id)
    detail = CapabilityDetail.model_validate(capability_detail(ctx, saved))
    assert detail.capability.name == cap.title and detail.transport == "fixture"


def test_legacy_call_without_config_or_snapshot_does_not_invent_transport(ctx, active_delivery):
    call = new_call(active_delivery)
    call.capability_id = "legacy.removed.capability"
    detail = capability_detail(ctx, call)
    assert "transport" not in detail and "kind" not in detail
    assert detail["capability_id"] == call.capability_id
    assert "无法确认传输来源" in detail["reason"]
