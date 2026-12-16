import pytest
from hypo_agent.schema import ToolInvocation
from hypo_agent.tools import Tools
from hypo_agent.tools.tests.test_intent_recovery import Interrupted


@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments,table", [
    ("archive.write", {"kind": "object", "data": {"type": "project", "title": "稳定背景",
        "body": "这里记录稳定说明", "labels": [{"info_class": "project_progress"}]},
        "source_refs": ["evt_test"]}, "objects"),
    ("route.handoff", {"reason": "转主任核对"}, "deliveries"),
    ("people.propose", {"draft": {"name": "无需权限变更的新同事"}, "reason": "登记"}, "persons"),
    ("node.propose", {"kind": "node", "draft": {"name": "原子节点", "kind": "manager",
        "scope": "测试稳定分工"}, "reason": "登记"}, "nodes"),
])
async def test_local_effect_and_result_rollback_as_one(ctx, active_delivery, monkeypatch, name, arguments, table):
    node, delivery = active_delivery
    repository = getattr(ctx.store, table)
    before = len(repository.list())
    async def enqueue(item):
        ctx.store.deliveries.put(item)
        return item
    monkeypatch.setattr(ctx.runtime, "deliver", enqueue)
    original = ctx.store.save_tool_result
    def interrupted(*args):
        raise Interrupted()
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="atomic-local", name=name, arguments=arguments)
    monkeypatch.setattr(ctx.store, "save_tool_result", interrupted)
    with pytest.raises(Interrupted):
        await ctx.tools.invoke(node.id, invocation)
    assert len(repository.list()) == before
    monkeypatch.setattr(ctx.store, "save_tool_result", original)
    restarted = Tools(ctx)
    result = await restarted.invoke(node.id, invocation)
    assert len(repository.list()) == before + 1
    assert await restarted.invoke(node.id, invocation) == result
    assert len(repository.list()) == before + 1
