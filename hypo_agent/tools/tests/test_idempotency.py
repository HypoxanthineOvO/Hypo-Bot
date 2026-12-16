import pytest
from hypo_agent.schema import ToolInvocation, AgentError


@pytest.mark.asyncio
async def test_tool_idempotency_and_late_rejection(ctx, active_delivery):
    node, delivery = active_delivery
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="same-call", name="outbox.send",
        arguments={"target": {"place": "console:owner"}, "content": [{"type": "text", "text": "测试答复"}]})
    first = await ctx.tools.invoke(node.id, invocation)
    assert await ctx.tools.invoke(node.id, invocation) == first
    assert len(ctx.store.sends.list()) == 1
    changed = invocation.model_copy(update={"arguments": {**invocation.arguments, "deferrable": True}})
    with pytest.raises(AgentError) as error:
        await ctx.tools.invoke(node.id, changed)
    assert error.value.error.code == "duplicate"
    delivery.status = "finished"
    ctx.store.deliveries.put(delivery)
    with pytest.raises(AgentError) as error:
        await ctx.tools.invoke(node.id, invocation.model_copy(update={"tool_call_id": "late"}))
    assert error.value.error.code == "forbidden"
    assert len(ctx.store.sends.list()) == 1


@pytest.mark.asyncio
async def test_tools_validate_arguments(ctx, active_delivery):
    node, delivery = active_delivery
    with pytest.raises(AgentError) as error:
        await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="bad",
            name="outbox.send", arguments={"target": {"place": "console:owner"}, "content": [], "from_node": "other"}))
    assert error.value.error.code == "invalid_request"
