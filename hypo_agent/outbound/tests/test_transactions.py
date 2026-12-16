import json
import sqlite3
import httpx
import pytest


@pytest.mark.asyncio
async def test_intent_and_route_are_visible_from_another_connection(ctx, make_send, adapter):
    request = make_send()
    def handle(req):
        assert ctx.store.depth == 0
        with sqlite3.connect(ctx.store.path / "core.db") as db:
            row = db.execute("SELECT data FROM sends WHERE id=?", (request.id,)).fetchone()
            assert json.loads(row[0])["status"] == "sending"
            route = db.execute("SELECT value FROM meta WHERE key=?", ("send_route:" + request.id,)).fetchone()
            assert route and "sim_qq:project-group" in route[0]
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        return httpx.Response(200, json={"channel_message_id": "one"})
    adapter(handle)
    assert (await ctx.outbound.send(request)).status == "sent"


@pytest.mark.asyncio
async def test_route_rolls_back_if_recording_intent_fails(ctx, make_send, monkeypatch):
    request = make_send()
    ctx.store.sends.put(request)
    def fail(*args, **kwargs):
        assert ctx.store.get_send_route(request.id) == "sim_qq:project-group"
        raise RuntimeError("流水账写入中断")
    monkeypatch.setattr(ctx.outbound, "record", fail)
    with pytest.raises(RuntimeError):
        await ctx.outbound.send(request)
    assert ctx.store.get_send_route(request.id) is None
    assert ctx.store.sends.require(request.id).status == "approved"


@pytest.mark.asyncio
async def test_pause_respects_runtime_and_adapter_retry_interval(ctx, monkeypatch):
    from hypo_agent.schema import Error
    from unittest.mock import AsyncMock
    sleep = AsyncMock()
    monkeypatch.setattr("hypo_agent.outbound.engine.asyncio.sleep", sleep)
    ctx.config.current.runtime.retry_interval_s = .4
    await ctx.outbound.pause(Error(code="rate_limited", message="稍后", retryable=True, retry_after_s=.9))
    sleep.assert_awaited_once_with(.9)
