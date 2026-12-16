import pytest
from hypo_agent.schema import AgentError, ToolInvocation
from hypo_agent.tools import Tools


class Interrupted(BaseException):
    """模拟进程被终止，不走普通异常补救。"""


@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments", [
    ("outbox.send", {"target": {"owner_tier": "info"},
                     "content": [{"type": "text", "text": "中断恢复测试"}]}),
    ("capability.call", {"capability_id": "project.sessions.recent", "args": {}}),
])
async def test_recover_completed_effect_after_result_gap(ctx, active_delivery, adapter_mock,
                                                        monkeypatch, name, arguments):
    node, delivery = active_delivery
    ctx.config.current.gate.dry_run = False
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="result-gap",
                                name=name, arguments=arguments)
    original_dispatch = ctx.tools.dispatch
    expected, effects, cap_calls = [], [], []
    original_capability = ctx.capability.call
    async def capability(*args):
        cap_calls.append(True)
        return await original_capability(*args)
    monkeypatch.setattr(ctx.capability, "call", capability)
    async def tracked(*args):
        result = await original_dispatch(*args)
        effects.append(True)
        expected.append(result.model_dump(mode="json"))
        return result
    monkeypatch.setattr(ctx.tools, "dispatch", tracked)
    original_save = ctx.store.save_tool_result
    def interrupted(*args):
        raise Interrupted()
    monkeypatch.setattr(ctx.store, "save_tool_result", interrupted)
    with pytest.raises(Interrupted):
        await ctx.tools.invoke(node.id, invocation)
    external_count = len([request for request in adapter_mock.requests if request.method == "POST"])
    monkeypatch.setattr(ctx.store, "save_tool_result", original_save)
    restarted = Tools(ctx)
    result = await restarted.invoke(node.id, invocation)
    assert result == expected[0]
    assert await restarted.invoke(node.id, invocation) == result
    assert len(effects) == 1
    assert len([request for request in adapter_mock.requests if request.method == "POST"]) == external_count
    assert len(cap_calls) == (1 if name == "capability.call" else 0)


@pytest.mark.asyncio
async def test_resume_intent_before_effect(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="before-effect",
        name="outbox.send", arguments={"target": {"owner_tier": "info"}, "content": []})
    async def interrupted(*args):
        raise Interrupted()
    monkeypatch.setattr(ctx.tools, "dispatch", interrupted)
    with pytest.raises(Interrupted):
        await ctx.tools.invoke(node.id, invocation)
    assert not ctx.store.sends.list()
    result = await Tools(ctx).invoke(node.id, invocation)
    assert result["snd_id"] == ctx.tools.effect_id(f"{delivery.id}:before-effect", "snd")
    assert len(ctx.store.sends.list()) == 1


@pytest.mark.asyncio
async def test_local_effect_rolls_back_if_result_is_not_saved(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="local-gap", name="task.open",
                                arguments={"title": "原子任务", "brief": "不能只写一半"})
    original_save = ctx.store.save_tool_result
    def interrupted(*args):
        raise Interrupted()
    monkeypatch.setattr(ctx.store, "save_tool_result", interrupted)
    with pytest.raises(Interrupted):
        await ctx.tools.invoke(node.id, invocation)
    assert not ctx.store.tasks.list()
    monkeypatch.setattr(ctx.store, "save_tool_result", original_save)
    assert (await Tools(ctx).invoke(node.id, invocation))["task"]["title"] == "原子任务"
    assert len(ctx.store.tasks.list()) == 1
