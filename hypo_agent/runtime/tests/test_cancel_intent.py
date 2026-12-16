import asyncio
import json
import pytest
from hypo_agent.runtime.tests.test_contract import delivery


@pytest.mark.asyncio
async def test_cancel_intent_exists_before_active_worker_is_stopped(ctx):
    runtime = ctx.runtime
    node = ctx.nodes.director()
    node.session_ref = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    ctx.store.nodes.put(node)
    item = delivery(ctx, node)
    item.status, item.submitted_at = "submitted", ctx.now()
    ctx.store.deliveries.put(item)
    await runtime.backend.submit(node.session_ref, item)
    ready = asyncio.Event()
    observed = []
    async def worker():
        try:
            ready.set()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?",
                (f"runtime_fence:{node.id}",)).fetchone()
            observed.append(json.loads(row[0]) if row else None)
            raise
    runtime.workers[node.id] = asyncio.create_task(worker())
    await ready.wait()
    try:
        await runtime.cancel(node.session_ref, item.id)
        assert observed and observed[0] and observed[0]["dlv_id"] == item.id
        assert observed[0]["status"] == "cancelled"
    finally:
        await runtime.stop()
