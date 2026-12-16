import asyncio
import pytest
from hypo_agent.runtime.tests.test_contract import runtime, delivery, settled


@pytest.mark.asyncio
async def test_timeout_cancels_and_rebuilds_before_next_submission(ctx, runtime, monkeypatch):
    node = ctx.nodes.director()
    ref = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    node.session_ref = ref
    ctx.store.nodes.put(node)
    first, second = delivery(ctx, node), delivery(ctx, node)
    runtime.test_fake.cancel_result = "unsupported"
    sequence, closed = [], []
    original_cancel = runtime.backend.cancel
    original_rebuild, original_submit, original_events = runtime.rebuild, runtime.submit, runtime.events
    async def cancel(*args):
        sequence.append("cancel")
        return await original_cancel(*args)
    async def rebuild(*args):
        sequence.append("rebuild")
        return await original_rebuild(*args)
    async def submit(current_ref, item):
        if item.id == second.id:
            assert current_ref != ref
            assert sequence.index("cancel") < sequence.index("rebuild")
            sequence.append("submit_next")
            ctx.config.current.runtime.delivery_timeout_s = 2
        return await original_submit(current_ref, item)
    async def events(current_ref, after):
        if current_ref == ref:
            await asyncio.sleep(1)
        else:
            async for item in original_events(current_ref, after):
                yield item
    async def close(id, reason):
        assert ctx.store.depth == 0
        assert ctx.store.deliveries.require(id).status == "failed"
        closed.append(id)
    monkeypatch.setattr(runtime.backend, "cancel", cancel)
    monkeypatch.setattr(runtime, "rebuild", rebuild)
    monkeypatch.setattr(runtime, "submit", submit)
    monkeypatch.setattr(runtime, "events", events)
    monkeypatch.setattr(ctx.gate, "close_delivery_asks", close, raising=False)
    ctx.config.current.runtime.delivery_timeout_s = .02
    await runtime.deliver(first)
    await runtime.deliver(second)
    assert (await settled(ctx, runtime, second)).status == "finished"
    assert ctx.store.deliveries.require(first.id).status == "failed"
    assert sequence == ["cancel", "rebuild", "submit_next"]
    assert closed == [first.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["cancelled", "not_running", "unsupported"])
async def test_fake_cancel_has_configurable_result(ctx, result):
    node = ctx.nodes.director()
    ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    item = delivery(ctx, node)
    await ctx.runtime.submit(ref, item)
    ctx.runtime.backend.cancel_result = result
    assert await ctx.runtime.cancel(ref, item.id) == result
