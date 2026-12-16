import pytest
from hypo_agent.schema import *


@pytest.mark.asyncio
async def test_merge_moves_only_safe_pending_work(ctx, active_delivery):
    director, calling = active_delivery
    source = NodeCard(id="nd_source", name="来源领域", kind="manager", scope="来源",
        aliases=["来源别名"], places=["test:source"], base_labels=[Label(info_class="progress")],
        seen_labels=[Label(info_class="money")])
    target = NodeCard(id="nd_target", name="目标领域", kind="manager", scope="目标",
        aliases=["目标别名"], places=["test:target"])
    child = NodeCard(id="nd_child", name="子节点", kind="chat", scope="子节点", parent_id=source.id)
    for node in (source, target, child):
        ctx.store.nodes.put(node)
    ctx.store.tasks.put(Task(id="tsk_merge", trace_id=calling.trace_id, owner_node=source.id,
        title="待办", brief="测试", status="running", updated_at=ctx.now()))
    for id, status in [("dlv_pending", "queued"), ("dlv_active", "submitted")]:
        ctx.store.deliveries.put(Delivery(id=id, trace_id=calling.trace_id, node_id=source.id,
            events=[], expect="note", status=status))
    result = await ctx.tools.invoke(director.id, ToolInvocation(dlv_id=calling.id,
        tool_call_id="merge", name="node.propose", arguments={"kind": "node",
        "draft": {"id": source.id}, "merge_into": target.id, "reason": "统一分工"}))
    assert result["id"] == target.id and result["status"] == "applied"
    assert not ctx.store.asks.list()
    merged = ctx.store.nodes.require(target.id)
    assert set(merged.places) == {"test:source", "test:target"}
    assert "来源别名" in merged.aliases and "目标别名" in merged.aliases
    assert merged.base_labels == source.base_labels and merged.seen_labels == source.seen_labels
    assert ctx.store.nodes.require(source.id).state == "archived"
    assert ctx.store.nodes.require(source.id).places == []
    assert ctx.store.nodes.require(child.id).parent_id == target.id
    assert ctx.store.tasks.require("tsk_merge").owner_node == target.id
    assert ctx.store.deliveries.require("dlv_pending").node_id == target.id
    assert ctx.store.deliveries.require("dlv_active").node_id == source.id
    assert any(e.summary == "来源领域并入了目标领域" for e in ctx.store.journal.list())


@pytest.mark.asyncio
@pytest.mark.parametrize("target_kind", ["director", "chat"])
async def test_merge_rejects_director_or_different_kind(ctx, active_delivery, target_kind):
    director, delivery = active_delivery
    source = NodeCard(id="nd_source", name="来源", kind="manager", scope="测试")
    target = NodeCard(id="nd_target", name="目标", kind=target_kind, scope="测试")
    for node in (source, target):
        ctx.store.nodes.put(node)
    with pytest.raises(AgentError) as exc:
        await ctx.tools.invoke(director.id, ToolInvocation(dlv_id=delivery.id,
            tool_call_id="bad-merge", name="node.propose", arguments={"kind": "node",
            "draft": {"id": source.id}, "merge_into": target.id, "reason": "测试"}))
    assert exc.value.error.code == "forbidden"
