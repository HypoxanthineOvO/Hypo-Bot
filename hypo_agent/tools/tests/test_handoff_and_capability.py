from datetime import timedelta
import pytest
from hypo_agent.schema import *


@pytest.mark.asyncio
async def test_handoff_preserves_delivery_contract(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    target = NodeCard(id="nd_recipient", name="接手领域", kind="manager", scope="测试")
    ctx.store.nodes.put(target)
    delivery.expect, delivery.facts = "task", {"original": "原始事实"}
    ctx.store.deliveries.put(delivery)
    forwarded = []
    async def enqueue(item):
        forwarded.append(item)
        return item
    monkeypatch.setattr(ctx.runtime, "deliver", enqueue)
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="handoff", name="route.handoff",
        arguments={"node_id": target.id, "reason": "归这个领域负责"})
    result = await ctx.tools.invoke(node.id, invocation)
    assert await ctx.tools.invoke(node.id, invocation) == result
    assert len(forwarded) == 1
    item = forwarded[0]
    assert item.trace_id == delivery.trace_id and item.events == delivery.events
    assert item.expect == "task" and item.facts == {
        "original": "原始事实", "handoff_reason": "归这个领域负责"}
    assert item.node_id == target.id and item.status == "queued"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ok", "waiting_ask", "denied"])
async def test_capability_response_and_read_labels(ctx, active_delivery, monkeypatch, status):
    node, delivery = active_delivery
    async def call(item):
        assert item.from_node == node.id and item.dlv_id == delivery.id
        assert item.trace_id == delivery.trace_id
        item.status = status
        item.labels = [Label(info_class="project_progress")]
        if status == "ok":
            item.result = {"progress": "已完成"}
        elif status == "waiting_ask":
            ctx.store.asks.put(Ask(id="ask_capability", code=42, trace_id=delivery.trace_id,
                from_node=node.id, question="是否执行", context=AskContext(who="主任", where="能力测试",
                quote="执行动作", guess="需要同意"), options=["同意", "拒绝"], urgency="now",
                blocks=CapBlock(cap_id=item.id), expires_at=ctx.now() + timedelta(hours=1)))
        else:
            item.last_error = Error(code="forbidden", message="这项能力没有获准执行")
        ctx.store.cap_calls.put(item)
        return item
    monkeypatch.setattr(ctx.capability, "call", call)
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="capability", name="capability.call",
                                arguments={"capability_id": "project.sessions.recent"})
    if status == "denied":
        with pytest.raises(AgentError) as exc:
            await ctx.tools.invoke(node.id, invocation)
        assert exc.value.error.code == "forbidden"
    else:
        result = await ctx.tools.invoke(node.id, invocation)
        assert result["status"] == status
        if status == "waiting_ask":
            assert result["ask_id"] == "ask_capability"
    assert ctx.store.get_delivery_labels(delivery.id) == (
        [Label(info_class="project_progress")] if status == "ok" else [])
