import asyncio
import pytest
from hypo_agent.schema import AgentError
from hypo_agent.runtime.tests.test_contract import delivery, settled


@pytest.mark.asyncio
async def test_failed_rebuild_keeps_next_delivery_queued_across_restart(ctx, monkeypatch):
    runtime = ctx.runtime
    node = ctx.nodes.director()
    ref = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    node.session_ref = ref
    ctx.store.nodes.put(node)
    first, second = delivery(ctx, node), delivery(ctx, node)
    runtime.backend.cancel_result = "unsupported"
    original_events = runtime.events
    async def stalled(*args):
        await asyncio.sleep(1)
        if False:
            yield None
    async def unavailable(*args):
        raise AgentError("unavailable", "重建暂不可用", True)
    async def close(*args):
        pass
    monkeypatch.setattr(runtime, "events", stalled)
    monkeypatch.setattr(runtime, "rebuild", unavailable)
    monkeypatch.setattr(ctx.gate, "close_delivery_asks", close, raising=False)
    ctx.config.current.runtime.delivery_timeout_s = .02
    await runtime.deliver(first)
    await runtime.deliver(second)
    assert (await settled(ctx, runtime, first)).status == "failed"
    await runtime.stop()
    assert ctx.store.deliveries.require(second.id).status == "queued"
    from hypo_agent.runtime import Runtime
    resumed = Runtime(ctx)
    ctx.runtime = resumed
    ctx.config.current.runtime.delivery_timeout_s = 2
    try:
        assert (await settled(ctx, resumed, second)).status == "finished"
        assert ctx.store.nodes.require(node.id).session_ref != ref
    finally:
        await resumed.stop()


@pytest.mark.asyncio
async def test_explicit_cancel_finishes_and_closes_asks_outside_transaction(ctx, monkeypatch):
    node = ctx.nodes.director()
    item = delivery(ctx, node)
    async def stalled(*args):
        await asyncio.sleep(5)
        if False:
            yield None
    calls = []
    async def close(id, reason):
        assert ctx.store.depth == 0
        assert ctx.store.deliveries.require(id).status == "cancelled"
        calls.append(id)
    monkeypatch.setattr(ctx.runtime, "events", stalled)
    monkeypatch.setattr(ctx.gate, "close_delivery_asks", close, raising=False)
    await ctx.runtime.deliver(item)
    for _ in range(100):
        if ctx.store.deliveries.require(item.id).status == "submitted":
            break
        await asyncio.sleep(.001)
    ref = ctx.store.nodes.require(node.id).session_ref
    assert await ctx.runtime.cancel(ref, item.id) in ("cancelled", "not_running")
    assert ctx.store.deliveries.require(item.id).status == "cancelled"
    assert calls == [item.id]
    await ctx.runtime.stop()
