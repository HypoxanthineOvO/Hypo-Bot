import asyncio
import httpx
import pytest


@pytest.mark.asyncio
async def test_ack_interrupted_recovery_query_is_not_repeated(ctx, make_send, adapter):
    request = make_send(status="unknown", attempts=1)
    request.id = "snd_ack_interrupted_query"
    ctx.store.sends.put(request)
    ctx.store.set_send_route(request.id, "sim_qq:project-group")
    entered = asyncio.Event()
    queries = []
    async def handle(req):
        queries.append(req)
        entered.set()
        await asyncio.Future()
    adapter(handle)
    task = asyncio.create_task(ctx.outbound.reconcile())
    await asyncio.wait_for(entered.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ctx.store.sends.require(request.id).status == "unknown"
    await ctx.outbound.reconcile()
    assert ctx.store.sends.require(request.id).status == "failed"
    assert len(queries) == 1
    ctx.gate.notify_owner.assert_not_called()
