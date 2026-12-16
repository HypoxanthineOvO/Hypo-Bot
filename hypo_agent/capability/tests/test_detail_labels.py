from unittest.mock import AsyncMock
import pytest
from hypo_agent.schema import CapabilityDetail, CapCall, Label, new_id
from hypo_agent.capability.details import capability_detail


@pytest.mark.parametrize("status,result,has_labels", [
    ("received", None, False), ("running", None, False),
    ("waiting_ask", None, False), ("denied", None, False),
    ("unknown", None, False), ("failed", None, False), ("ok", None, False),
    ("ok", {"dry_run": True}, False),
    ("received", {"old_result": True}, False),
    ("running", {"partial_result": True}, False),
    ("unknown", {"unconfirmed_result": True}, False),
    ("ok", {"lessons": []}, True),
    ("failed", {"partial_result": True}, True),
])
def test_detail_labels_require_actual_returned_content(ctx, active_delivery, status, result, has_labels):
    node, delivery = active_delivery
    declared = [Label(info_class="schedule", node_id=node.id)]
    call = CapCall(id=new_id("cap"), trace_id=delivery.trace_id, dlv_id=delivery.id,
        from_node=node.id, capability_id="booking.lessons.list", args={},
        status=status, result=result, labels=declared)
    detail = CapabilityDetail.model_validate(capability_detail(ctx, call))
    assert bool(detail.labels) is has_labels
    if has_labels:
        assert detail.labels[0].info_class == "schedule"
        assert detail.labels[0].node_id == node.id and detail.labels[0].name
    # 明细的显示规则不能清空能力调用本身的安全标签。
    assert call.labels == declared


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["waiting_ask", "denied", "ok"])
async def test_non_executed_gate_results_do_not_claim_returned_labels(ctx, active_delivery, monkeypatch, status):
    node, delivery = active_delivery

    async def check(call, capability):
        call.status = status
        if status == "ok":
            call.result = {"dry_run": True}
        return call

    monkeypatch.setattr(ctx.gate, "check_capability", check)
    execute = AsyncMock()
    monkeypatch.setattr(ctx.capability.transport, "call", execute)
    call = CapCall(id=new_id("cap"), trace_id=delivery.trace_id, dlv_id=delivery.id,
        from_node=node.id, capability_id="booking.lessons.create", args={}, status="received")
    result = await ctx.capability.call(call)
    assert result.labels and ctx.store.cap_calls.require(call.id).labels == result.labels
    entries = [e for e in ctx.store.journal.list(trace_id=call.trace_id) if e.module == "X1"]
    assert entries
    assert all(CapabilityDetail.model_validate(e.detail).labels == [] for e in entries)
    execute.assert_not_awaited()
