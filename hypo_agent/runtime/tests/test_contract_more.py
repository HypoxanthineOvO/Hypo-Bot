import asyncio
import pytest
from hypo_agent.schema import ToolInvocation, AgentError
from hypo_agent.runtime.tests.test_contract import runtime, delivery, settled


@pytest.mark.asyncio
async def test_missing_and_rebuild(ctx, runtime):
    node = ctx.nodes.director()
    bootstrap = ctx.nodes.bootstrap(node)
    ref = await runtime.ensure(node, bootstrap)
    node.session_ref = ref
    node.seen_labels = [{"info_class": "money"}]
    runtime.test_fake.set_mode("missing")
    assert await runtime.status(ref) == "missing"
    rebuilt = await runtime.rebuild(node, bootstrap)
    assert rebuilt != ref and await runtime.status(rebuilt) == "idle"
    assert ctx.store.nodes.require(node.id).seen_labels == []
    item = delivery(ctx, node)
    await runtime.deliver(item)
    assert (await settled(ctx, runtime, item)).status == "finished"


@pytest.mark.asyncio
async def test_queue_order(ctx, runtime):
    node = ctx.nodes.director()
    first, second = delivery(ctx, node), delivery(ctx, node)
    original = runtime.submit
    async def checked_submit(ref, item):
        if item.id == second.id:
            assert ctx.store.deliveries.require(first.id).status == "finished"
        await original(ref, item)
    runtime.submit = checked_submit
    await runtime.deliver(first)
    await runtime.deliver(second)
    assert (await settled(ctx, runtime, second)).status == "finished"
    ref = ctx.store.nodes.require(node.id).session_ref
    outputs = [e async for e in runtime.events(ref, 0)]
    assert list(dict.fromkeys(e.dlv_id for e in outputs)) == [first.id, second.id]


@pytest.mark.asyncio
async def test_timeout_late_tool_and_next(ctx, runtime):
    node = ctx.nodes.director()
    first, second = delivery(ctx, node), delivery(ctx, node)
    original = runtime.events
    async def stalled(ref, after_seq):
        await asyncio.sleep(1)
        if False:
            yield None
    runtime.events = stalled
    ctx.config.current.runtime.delivery_timeout_s = .02
    await runtime.deliver(first)
    assert (await settled(ctx, runtime, first)).status == "failed"
    with pytest.raises(AgentError) as error:
        await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=first.id, tool_call_id="late",
            name="outbox.send", arguments={"target": {"place": "console:owner"}, "content": []}))
    assert error.value.error.code == "forbidden"
    runtime.events = original
    ctx.config.current.runtime.delivery_timeout_s = 2
    await runtime.deliver(second)
    assert (await settled(ctx, runtime, second)).status == "finished"
    assert not ctx.store.sends.list(dlv_id=first.id)
    assert len(ctx.store.sends.list(dlv_id=second.id)) == 1
