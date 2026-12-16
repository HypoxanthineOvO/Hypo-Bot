import pytest
from hypo_agent.schema import ToolInvocation, Event, Place
from hypo_agent.tools import Tools
from hypo_agent.tools.tests.test_intent_recovery import Interrupted

ASK_ARGS = {"question": "是否继续？", "context": {"who": "主任", "where": "测试",
            "quote": "需要确认", "guess": "等待答复"}, "options": ["同意", "拒绝"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments", [("ask.owner", ASK_ARGS), ("people.propose", {
    "draft": {"name": "原子提议人物", "global_level": 3}, "reason": "测试"}),
    ("node.propose", {"kind": "place", "draft": {"place_key": "test:atomic", "title": "测试群",
    "kind": "group", "audience_level": 2}, "reason": "测试"})])
async def test_ask_or_direct_proposal_commits_with_tool_result(ctx, active_delivery, adapter_mock,
                                                     monkeypatch, name, arguments):
    node, delivery = active_delivery
    if name == "node.propose":
        ctx.store.events.put(Event(id="evt_atomic_place", kind="message", dedup_key="atomic-place",
            occurred_at=ctx.now(), received_at=ctx.now(), channel_id="test", bat_id="bat_atomic_place",
            place=Place(id="atomic", kind="group", title="测试群")))
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="atomic-ask", name=name, arguments=arguments)
    original_save, original_ask = ctx.store.save_tool_result, ctx.gate.ask
    observed = []
    async def ask(*args, **kwargs):
        assert ctx.store.depth > 0 and kwargs["notify"] is False
        assert kwargs["ask_id"] == ctx.tools.effect_id(f"{delivery.id}:atomic-ask", "ask")
        observed.append(kwargs["ask_id"])
        return await original_ask(*args, **kwargs)
    def interrupted(*args):
        raise Interrupted()
    monkeypatch.setattr(ctx.gate, "ask", ask)
    monkeypatch.setattr(ctx.store, "save_tool_result", interrupted)
    people_before = len(ctx.store.persons.list())
    with pytest.raises(Interrupted):
        await ctx.tools.invoke(node.id, invocation)
    assert not ctx.store.asks.list() and not adapter_mock.requests
    assert len(ctx.store.persons.list()) == people_before
    assert ctx.store.places.get("test:atomic") is None
    monkeypatch.setattr(ctx.store, "save_tool_result", original_save)
    result = await Tools(ctx).invoke(node.id, invocation)
    if name == "ask.owner":
        assert result["ask_id"] == observed[0] == observed[-1]
        assert len(ctx.store.asks.list()) == 1
        assert len([r for r in adapter_mock.requests if r.method == "POST"]) == 1
    else:
        assert result["status"] == "applied" and result.get("ask_id") is None
        assert not observed and not ctx.store.asks.list() and not adapter_mock.requests
        if name == "people.propose":
            assert ctx.store.persons.require(result["id"]).global_level == 3
        else:
            assert ctx.store.places.require(result["id"]).audience_level == 2
        assert await Tools(ctx).invoke(node.id, invocation) == result


@pytest.mark.asyncio
async def test_cached_ask_result_recovers_interrupted_notification(ctx, active_delivery, adapter_mock, monkeypatch):
    node, delivery = active_delivery
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="notice-gap", name="ask.owner",
                                arguments=ASK_ARGS)
    original_notice = ctx.gate.send_ask_notice
    async def interrupted(ask_id):
        assert ctx.store.depth == 0
        assert ctx.store.db.execute("SELECT 1 FROM tool_results").fetchone()
        raise Interrupted()
    monkeypatch.setattr(ctx.gate, "send_ask_notice", interrupted)
    with pytest.raises(Interrupted):
        await ctx.tools.invoke(node.id, invocation)
    assert len(ctx.store.asks.list()) == 1 and not adapter_mock.requests
    monkeypatch.setattr(ctx.gate, "send_ask_notice", original_notice)
    restarted = Tools(ctx)
    result = await restarted.invoke(node.id, invocation)
    assert await restarted.invoke(node.id, invocation) == result
    assert len(ctx.store.asks.list()) == 1
    assert len([r for r in adapter_mock.requests if r.method == "POST"]) == 1
