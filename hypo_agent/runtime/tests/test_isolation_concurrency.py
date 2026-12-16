import asyncio
import json
import pytest
from hypo_agent.runtime.tests.test_contract import delivery


@pytest.mark.asyncio
async def test_concurrent_isolation_rebuilds_only_once(ctx, monkeypatch):
    runtime = ctx.runtime
    node = ctx.nodes.director()
    node.session_ref = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    ctx.store.nodes.put(node)
    failed = delivery(ctx, node)
    failed.status = "failed"
    ctx.store.deliveries.put(failed)
    ctx.store.db.execute("INSERT INTO meta VALUES(?,?)", (f"runtime_fence:{node.id}", json.dumps({
        "session_ref": node.session_ref, "dlv_id": failed.id, "status": "failed",
        "error": {"code": "timeout", "message": "等待隔离"}})))
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    original = runtime.rebuild
    async def delayed(*args):
        calls.append(True)
        entered.set()
        await release.wait()
        return await original(*args)
    monkeypatch.setattr(runtime, "rebuild", delayed)
    first = asyncio.create_task(runtime._isolate(node))
    await entered.wait()
    second = asyncio.create_task(runtime._isolate(node))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second)
    assert len(calls) == 1
    assert ctx.store.nodes.require(node.id).session_ref != node.session_ref


@pytest.mark.asyncio
async def test_recovered_cancel_intent_does_not_bypass_failed_isolation(ctx, monkeypatch):
    from hypo_agent.schema import AgentError
    runtime = ctx.runtime
    node = ctx.nodes.director()
    node.session_ref = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    ctx.store.nodes.put(node)
    first, second = delivery(ctx, node), delivery(ctx, node)
    first.status, first.submitted_at = "submitted", ctx.now()
    ctx.store.deliveries.put(first)
    ctx.store.deliveries.put(second)
    await runtime.backend.submit(node.session_ref, first)
    runtime.backend.cancel_result = "unsupported"
    ctx.store.db.execute("INSERT INTO meta VALUES(?,?)", (f"runtime_fence:{node.id}", json.dumps({
        "session_ref": node.session_ref, "dlv_id": first.id, "status": "failed",
        "error": {"code": "timeout", "message": "核心在取消途中重启"}})))
    async def unavailable(*args):
        raise AgentError("unavailable", "暂不能重建", True)
    monkeypatch.setattr(runtime, "rebuild", unavailable)
    try:
        await runtime.run_once()
        await asyncio.gather(*runtime.workers.values())
        assert ctx.store.deliveries.require(first.id).status == "failed"
        assert ctx.store.deliveries.require(second.id).status == "queued"
        assert await runtime.backend.has_delivery(node.session_ref, second.id) == "absent"
    finally:
        await runtime.stop()
