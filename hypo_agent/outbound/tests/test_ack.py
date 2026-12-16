from unittest.mock import AsyncMock
import httpx
import pytest
from hypo_agent.schema import OwnerTarget


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_phase", ["capabilities", "send"])
async def test_ack_definite_failure_has_no_retry_fallback_or_notification(
        ctx, make_send, adapter, monkeypatch, failure_phase):
    request = make_send(target=OwnerTarget(owner_tier="info"))
    request.id = "snd_ack_one"
    ctx.config.current.runtime.retries = 10
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda r: [
        "sim_qq:owner-direct", "sim_tg:owner-direct"], raising=False)
    pause = AsyncMock()
    monkeypatch.setattr(ctx.outbound, "pause", pause)
    operations = []
    def handle(req):
        operations.append(req.method)
        assert "/sim_qq/" in req.url.path
        if failure_phase == "send" and req.method == "GET":
            return httpx.Response(200, json={"can_send": True})
        return httpx.Response(403, json={"code": "forbidden", "message": "拒绝发送"})
    adapter(handle)
    result = await ctx.outbound.send(request)
    assert result.status == "failed" and result.attempts == 1
    assert operations == (["GET"] if failure_phase == "capabilities" else ["GET", "POST"])
    entries = [entry for entry in ctx.store.journal.list() if entry.module == "A4"]
    assert len([entry for entry in entries if entry.outcome == "failed"]) == 1
    pause.assert_not_awaited()
    ctx.gate.notify_owner.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("query_state,final_status", [("sent", "sent"), ("not_seen", "failed")])
async def test_ack_timeout_is_queried_only_once_during_recovery_and_never_resent(
        ctx, make_send, adapter, monkeypatch, query_state, final_status):
    request = make_send()
    request.id = "snd_ack_timeout"
    operations = []
    pause = AsyncMock()
    monkeypatch.setattr(ctx.outbound, "pause", pause)
    def handle(req):
        operations.append(req.method)
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        if req.method == "POST":
            raise httpx.ReadTimeout("确认丢失")
        assert ctx.store.sends.require(request.id).status == "unknown"
        return httpx.Response(200, json={"state": query_state, "channel_message_id": "one"})
    adapter(handle)
    assert (await ctx.outbound.send(request)).status == "unknown"
    assert operations == ["GET", "POST"]
    await ctx.outbound.reconcile()
    await ctx.outbound.reconcile()
    result = ctx.store.sends.require(request.id)
    assert result.status == final_status and result.attempts == 1
    assert operations == ["GET", "POST", "GET"]
    pause.assert_not_awaited()
    ctx.gate.notify_owner.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["sending", "unknown"])
@pytest.mark.parametrize("failure", ["timeout", "unavailable"])
async def test_ack_recovery_query_failure_is_terminal_without_another_query(
        ctx, make_send, adapter, status, failure):
    request = make_send(status=status, attempts=1)
    request.id = "snd_ack_recovery"
    ctx.store.sends.put(request)
    ctx.store.set_send_route(request.id, "sim_qq:project-group")
    queries = []
    def handle(req):
        queries.append(req)
        assert req.method == "GET" and req.url.path.endswith(request.id)
        if failure == "timeout":
            raise httpx.ReadTimeout("查询暂时无响应")
        return httpx.Response(503, json={"code": "unavailable", "message": "稍后", "retryable": True})
    adapter(handle)
    await ctx.outbound.reconcile()
    await ctx.outbound.reconcile()
    assert ctx.store.sends.require(request.id).status == "failed"
    assert len(queries) == 1
    ctx.gate.notify_owner.assert_not_called()


@pytest.mark.asyncio
async def test_non_core_ack_prefix_does_not_bypass_normal_failure_handling(ctx, make_send, adapter):
    request = make_send()
    request.id, request.dlv_id = "snd_ack_not_core", "dlv_test"
    request.from_node = "nd_test"
    adapter(lambda req: httpx.Response(503, json={
        "code": "unavailable", "message": "稍后", "retryable": True}))
    result = await ctx.outbound.send(request)
    assert result.status == "failed" and result.attempts == 3
    ctx.gate.notify_owner.assert_awaited_once()
