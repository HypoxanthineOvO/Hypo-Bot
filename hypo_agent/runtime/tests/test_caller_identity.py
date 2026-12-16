import pytest
from hypo_agent.schema import DeliverDetail, ToolCallDetail
from hypo_agent.runtime.tests.test_contract import runtime, delivery, settled


@pytest.mark.asyncio
async def test_tool_and_delivery_details_share_actual_backend_identity(ctx, runtime):
    runtime.test_fake.script = lambda *args: [{"type": "tool_call", "data": {
        "name": "task.open", "arguments": {"title": "标记来源", "brief": "一次调用"}}}]
    node = ctx.nodes.director()
    item = delivery(ctx, node)
    await runtime.deliver(item)
    await settled(ctx, runtime, item)
    await runtime.workers[node.id]
    backend = "fake"
    impl = "fake" if backend == "fake" else "real"
    assert runtime.backend_name == backend and runtime.impl == impl
    entries = ctx.store.journal.list(trace_id=item.trace_id)
    tools = [ToolCallDetail.model_validate(entry.detail) for entry in entries if entry.action == "tool_call"]
    deliveries = [DeliverDetail.model_validate(entry.detail) for entry in entries if entry.action == "deliver"]
    assert len(tools) == 1 and len(deliveries) == 3
    assert all(detail.caller_impl == impl and detail.caller_backend == backend for detail in tools)
    assert all(detail.impl == impl and detail.backend == backend for detail in deliveries)
    assert next(entry for entry in entries if entry.action == "tool_call").module == "C3"
