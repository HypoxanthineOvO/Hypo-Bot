"""重启后靠 snd_id 查询回收的发送结果，可选地给原节点补一条 note。"""
from unittest.mock import AsyncMock
import httpx
import pytest


@pytest.fixture
def delivered(ctx, monkeypatch):
    def put(note):
        note.status = "queued"
        ctx.store.deliveries.put(note)
        return note
    deliver = AsyncMock(side_effect=put)
    monkeypatch.setattr(ctx.runtime, "deliver", deliver)
    return deliver


def pending(ctx, make_send, active_delivery, status="sending"):
    node, delivery = active_delivery
    request = make_send(status=status, attempts=1).model_copy(update={
        "from_node": node.id, "dlv_id": delivery.id, "trace_id": delivery.trace_id})
    ctx.store.sends.put(request)
    ctx.store.set_send_route(request.id, "sim_qq:project-group")
    return node, delivery, request


def notes(ctx):
    return [d for d in ctx.store.deliveries.list(limit=None) if d.id.startswith("dlv_send_recovered_")]


@pytest.mark.asyncio
async def test_queried_sent_result_notifies_original_node_once(ctx, make_send, active_delivery,
                                                               adapter, delivered):
    ctx.config.current.runtime.notify_recovered_sends = True
    node, delivery, request = pending(ctx, make_send, active_delivery)
    adapter(lambda req: httpx.Response(200, json={"state": "sent", "channel_message_id": "once"}))
    await ctx.outbound.reconcile()
    await ctx.outbound.reconcile()
    await ctx.outbound.send(ctx.store.sends.require(request.id))
    assert ctx.store.sends.require(request.id).status == "sent"
    [note] = notes(ctx)
    assert delivered.await_count == 1
    assert note.node_id == node.id and note.expect == "note" and note.origin_dlv_id == delivery.id
    assert note.reply_place == delivery.reply_place and note.trace_id == delivery.trace_id
    assert note.facts["snd_id"] == request.id and note.facts["result"] == "sent"
    assert "已发出" in note.facts["message"]


@pytest.mark.asyncio
async def test_not_sent_result_is_reported_as_not_sent(ctx, make_send, active_delivery, adapter, delivered):
    ctx.config.current.runtime.notify_recovered_sends = True
    ctx.config.current.runtime.retries = 0
    _, _, request = pending(ctx, make_send, active_delivery, status="unknown")
    adapter(lambda req: httpx.Response(200, json={"state": "not_seen"}))
    await ctx.outbound.reconcile()
    assert ctx.store.sends.require(request.id).status == "failed"
    [note] = notes(ctx)
    assert note.facts["result"] == "not_sent" and note.facts["status"] == "failed"
    assert "未发出" in note.facts["message"]


@pytest.mark.asyncio
async def test_unresolved_query_waits_then_notifies_after_resolution(ctx, make_send, active_delivery,
                                                                     adapter, delivered):
    ctx.config.current.runtime.notify_recovered_sends = True
    _, _, request = pending(ctx, make_send, active_delivery)
    adapter(lambda req: httpx.Response(503, json={"code": "unavailable", "message": "稍后"}))
    await ctx.outbound.reconcile()
    assert ctx.store.sends.require(request.id).status == "unknown" and not notes(ctx)
    adapter(lambda req: httpx.Response(200, json={"state": "sent", "channel_message_id": "late"}))
    await ctx.outbound.reconcile()
    assert [n.facts["result"] for n in notes(ctx)] == ["sent"]


@pytest.mark.asyncio
async def test_switch_off_by_default_sends_no_note(ctx, make_send, active_delivery, adapter, delivered):
    assert ctx.config.current.runtime.notify_recovered_sends is False
    _, _, request = pending(ctx, make_send, active_delivery)
    adapter(lambda req: httpx.Response(200, json={"state": "sent", "channel_message_id": "once"}))
    await ctx.outbound.reconcile()
    assert ctx.store.sends.require(request.id).status == "sent"
    assert not notes(ctx) and delivered.await_count == 0


@pytest.mark.asyncio
async def test_core_sends_and_normal_sends_are_not_reported(ctx, make_send, active_delivery,
                                                            adapter, delivered):
    ctx.config.current.runtime.notify_recovered_sends = True
    core = make_send(status="sending", attempts=1)
    ctx.store.sends.put(core)
    ctx.store.set_send_route(core.id, "sim_qq:project-group")
    def handle(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        if req.method == "GET":
            return httpx.Response(200, json={"state": "sent", "channel_message_id": "core"})
        return httpx.Response(200, json={"channel_message_id": "fresh"})
    adapter(handle)
    await ctx.outbound.reconcile()
    node, delivery = active_delivery
    fresh = make_send().model_copy(update={
        "from_node": node.id, "dlv_id": delivery.id, "trace_id": delivery.trace_id})
    assert (await ctx.outbound.send(fresh)).status == "sent"
    assert not notes(ctx) and delivered.await_count == 0
