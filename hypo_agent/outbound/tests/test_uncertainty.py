import asyncio
import httpx
import pytest
from hypo_agent.schema import OwnerTarget


@pytest.mark.asyncio
async def test_unavailable_query_never_resends_or_changes_route(ctx, make_send, adapter, monkeypatch):
    request = make_send(target=OwnerTarget(owner_tier="info"))
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda r: ["sim_qq:project-group", "sim_tg:owner-direct"], raising=False)
    operations = []
    def handle(req):
        operations.append(req.method)
        assert "/sim_qq/" in req.url.path
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        raise httpx.ReadTimeout("暂不可查")
    adapter(handle)
    assert (await ctx.outbound.send(request)).status == "unknown"
    await ctx.outbound.reconcile()
    assert operations == ["GET", "POST", "GET", "GET"]
    assert ctx.store.sends.require(request.id).status == "unknown"
    ctx.gate.notify_owner.assert_not_called()


@pytest.mark.parametrize(("code", "status"), [("timeout", 504), ("unavailable", 503)])
async def test_ambiguous_error_response_queries_original_adapter_without_fallback(
        ctx, make_send, adapter, monkeypatch, code, status):
    request = make_send(target=OwnerTarget(owner_tier="important", topic="ops"))
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda _: ["sim_wechat:owner-direct", "console:owner"])
    calls = []

    def handle(req):
        calls.append((req.method, req.url.path))
        assert req.url.path.startswith("/sim_wechat/")
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        if req.method == "POST":
            return httpx.Response(status, json={"code": code, "message": "发送暂未确认"})
        assert ctx.store.sends.require(request.id).status == "unknown"
        if len(calls) == 3:
            return httpx.Response(503, json={"code": "unavailable", "message": "仍未确认"})
        return httpx.Response(200, json={"state": "sent", "channel_message_id": "resolved"})

    adapter(handle)
    assert (await ctx.outbound.send(request)).status == "unknown"
    await ctx.outbound.reconcile()
    saved = ctx.store.sends.require(request.id)
    assert saved.status == "sent" and saved.channel_message_id == "resolved" and saved.attempts == 1
    assert [method for method, _ in calls] == ["GET", "POST", "GET", "GET"]
    assert ctx.store.get_send_route(request.id) == "sim_wechat:owner-direct"


@pytest.mark.asyncio
async def test_concurrent_submissions_and_terminal_replay_send_once(ctx, make_send, adapter):
    request = make_send()
    posts = []
    async def handle(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        posts.append(req)
        await asyncio.sleep(0)
        return httpx.Response(200, json={"channel_message_id": "one"})
    adapter(handle)
    results = await asyncio.gather(*(ctx.outbound.send(request.model_copy(deep=True)) for _ in range(3)))
    assert all(result.status == "sent" for result in results)
    assert len(posts) == 1
    assert (await ctx.outbound.send(request)).status == "sent"
    assert len(posts) == 1


@pytest.mark.asyncio
async def test_cancelled_core_leaves_committed_intent(ctx, make_send, adapter):
    request = make_send()
    entered = asyncio.Event()
    async def handle(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        entered.set()
        await asyncio.Future()
    adapter(handle)
    task = asyncio.create_task(ctx.outbound.send(request))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ctx.store.sends.require(request.id).status == "sending"
    assert ctx.store.get_send_route(request.id) == "sim_qq:project-group"
