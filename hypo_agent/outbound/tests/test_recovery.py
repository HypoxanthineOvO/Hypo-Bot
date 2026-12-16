import asyncio
import httpx
import pytest
from hypo_agent.schema import OwnerTarget


@pytest.mark.asyncio
async def test_timeout_queries_before_any_retry(ctx, make_send, adapter):
    request = make_send()
    operations = []
    def handle(req):
        operations.append((req.method, req.url.path))
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        if req.method == "POST":
            raise httpx.ReadTimeout("回执丢失")
        return httpx.Response(200, json={"state": "sent", "channel_message_id": "one"})
    adapter(handle)
    result = await ctx.outbound.send(request)
    assert result.status == "sent" and result.attempts == 1
    assert [method for method, _ in operations] == ["GET", "POST", "GET"]
    statuses = [j.detail["status"] for j in ctx.store.journal.list() if j.module == "A4"]
    assert statuses == ["sending", "sending", "unknown", "unknown", "sent"]
    assert [j.detail["phase"] for j in ctx.store.journal.list() if j.module == "A4"] == [
        "intent", "attempt", "result", "query_intent", "query_result"]


@pytest.mark.asyncio
async def test_unknown_not_seen_resends_same_key_and_route(ctx, make_send, adapter, monkeypatch):
    request = make_send(target=OwnerTarget(owner_tier="info"), status="unknown", attempts=1)
    ctx.store.sends.put(request)
    ctx.store.set_send_route(request.id, "sim_qq:project-group")
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda r: ["sim_tg:owner-direct"], raising=False)
    operations = []
    def handle(req):
        operations.append((req.method, req.url.path))
        assert "/sim_qq/" in req.url.path
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        if req.method == "GET":
            return httpx.Response(200, json={"state": "not_seen"})
        assert ctx.store.sends.require(request.id).status == "sending"
        return httpx.Response(200, json={"channel_message_id": "one"})
    adapter(handle)
    await ctx.outbound.reconcile()
    result = ctx.store.sends.require(request.id)
    assert result.status == "sent" and result.attempts == 2
    assert [method for method, _ in operations] == ["GET", "GET", "POST"]
    assert ctx.store.get_send_route(request.id) == "sim_qq:project-group"


@pytest.mark.asyncio
async def test_startup_sending_becomes_unknown_before_query(ctx, make_send, adapter):
    request = make_send(status="sending", attempts=1)
    ctx.store.sends.put(request)
    ctx.store.set_send_route(request.id, "sim_qq:project-group")
    def handle(req):
        assert ctx.store.sends.require(request.id).status == "unknown"
        assert req.method == "GET" and req.url.path.endswith(request.id)
        return httpx.Response(200, json={"state": "sent", "channel_message_id": "once"})
    adapter(handle)
    await ctx.outbound.reconcile()
    assert ctx.store.sends.require(request.id).status == "sent"
    assert ctx.store.sends.require(request.id).attempts == 1


@pytest.mark.asyncio
async def test_not_seen_with_exhausted_budget_stops_without_post(ctx, make_send, adapter):
    ctx.config.current.runtime.retries = 0
    request = make_send(status="unknown", attempts=1)
    ctx.store.sends.put(request)
    ctx.store.set_send_route(request.id, "sim_qq:project-group")
    def handle(req):
        assert req.method == "GET" and req.url.path.endswith(request.id)
        return httpx.Response(200, json={"state": "not_seen"})
    adapter(handle)
    await ctx.outbound.reconcile()
    assert ctx.store.sends.require(request.id).status == "failed"
    statuses = [j.detail.get("status") for j in ctx.store.journal.list() if j.module == "A4"]
    assert statuses == ["unknown", "sending", "failed"]
    ctx.gate.notify_owner.assert_awaited_once()
