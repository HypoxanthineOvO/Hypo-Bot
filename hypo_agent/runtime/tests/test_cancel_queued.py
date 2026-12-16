import asyncio
import pytest
from hypo_agent.runtime.tests.test_contract import delivery


@pytest.mark.asyncio
async def test_cancelling_queued_delivery_does_not_rebuild_active_session(ctx, monkeypatch):
    runtime = ctx.runtime
    node = ctx.nodes.director()
    first, second = delivery(ctx, node), delivery(ctx, node)
    runtime.backend.cancel_result = "unsupported"
    async def stalled(*args):
        await asyncio.sleep(5)
        if False:
            yield None
    async def close(*args):
        pass
    rebuilt = []
    original = runtime.rebuild
    async def rebuild(*args):
        rebuilt.append(True)
        return await original(*args)
    monkeypatch.setattr(runtime, "events", stalled)
    monkeypatch.setattr(runtime, "rebuild", rebuild)
    monkeypatch.setattr(ctx.gate, "close_delivery_asks", close)
    await runtime.deliver(first)
    await runtime.deliver(second)
    for _ in range(100):
        if ctx.store.deliveries.require(first.id).status == "submitted":
            break
        await asyncio.sleep(.001)
    ref = ctx.store.nodes.require(node.id).session_ref
    try:
        assert await runtime.cancel(ref, second.id) == "not_running"
        assert ctx.store.deliveries.require(second.id).status == "cancelled"
        assert ctx.store.deliveries.require(first.id).status == "submitted"
        assert not rebuilt and not runtime.backend.cancel_calls
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_queued_cancel_does_not_clear_previous_delivery_fence(ctx, monkeypatch):
    import json
    from hypo_agent.schema import AgentError
    runtime = ctx.runtime
    node = ctx.nodes.director()
    node.session_ref = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    ctx.store.nodes.put(node)
    first, second = delivery(ctx, node), delivery(ctx, node)
    first.status = "failed"
    ctx.store.deliveries.put(first)
    ctx.store.deliveries.put(second)
    key = f"runtime_fence:{node.id}"
    ctx.store.db.execute("INSERT INTO meta VALUES(?,?)", (key, json.dumps({
        "session_ref": node.session_ref, "dlv_id": first.id, "status": "failed",
        "error": {"code": "timeout", "message": "仍待隔离"}})))
    async def unavailable(*args):
        raise AgentError("unavailable", "还不能重建", True)
    monkeypatch.setattr(runtime, "_isolate", unavailable)
    assert await runtime.cancel(node.session_ref, second.id) == "not_running"
    assert ctx.store.db.execute("SELECT 1 FROM meta WHERE key=?", (key,)).fetchone()
    await runtime.stop()
