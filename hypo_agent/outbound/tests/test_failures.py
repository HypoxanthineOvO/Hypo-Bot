import httpx
import pytest
from hypo_agent.schema import OwnerTarget


@pytest.mark.asyncio
async def test_retryable_errors_use_bounded_budget_and_backoff(ctx, make_send, adapter, monkeypatch):
    request = make_send()
    pauses, posts, queries = [], [], []
    async def pause(error):
        pauses.append(error.retry_after_s)
    monkeypatch.setattr(ctx.outbound, "pause", pause)
    def handle(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        if req.method == "GET":
            queries.append(req.url.path)
            return httpx.Response(200, json={"state": "not_seen"})
        posts.append(req)
        if len(posts) < 3:
            return httpx.Response(429, json={"code": "rate_limited", "message": "稍后再试",
                                           "retryable": True, "retry_after_s": 2})
        return httpx.Response(200, json={"channel_message_id": "done"})
    adapter(handle)
    result = await ctx.outbound.send(request)
    assert result.status == "sent" and result.attempts == 3
    assert pauses == [2, 2]
    assert len(queries) == 2
    entries = [j for j in ctx.store.journal.list() if j.module == "A4"]
    assert sum(j.outcome == "failed" for j in entries) == 2
    ctx.gate.notify_owner.assert_not_called()


@pytest.mark.asyncio
async def test_retry_exhaustion_notifies_owner_once(ctx, make_send, adapter):
    request = make_send()
    def handle(req):
        return httpx.Response(503, json={"code": "unavailable", "message": "稍后再试", "retryable": True})
    adapter(handle)
    result = await ctx.outbound.send(request)
    assert result.status == "failed" and result.attempts == 3
    assert ctx.store.sends.require(request.id).status == "failed"
    ctx.gate.notify_owner.assert_awaited_once()
    assert ctx.gate.notify_owner.call_args.args[0] == "info"
    await ctx.outbound.send(request)
    ctx.gate.notify_owner.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "code"), [(403, "forbidden"), (400, "invalid_request"), (401, "unauthorized")])
async def test_known_failure_tries_owner_fallback_in_order(ctx, make_send, adapter, monkeypatch, status, code):
    request = make_send(target=OwnerTarget(owner_tier="info"))
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda r: ["sim_qq:owner-direct", "sim_tg:owner-direct"], raising=False)
    posts = []
    def handle(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        posts.append(req.url.path)
        if "/sim_qq/" in req.url.path:
            assert req.method == "POST"
            return httpx.Response(status, json={"code": code, "message": "拒绝发送"})
        assert ctx.store.get_send_route(request.id) == "sim_tg:owner-direct"
        return httpx.Response(200, json={"channel_message_id": "fallback"})
    adapter(handle)
    result = await ctx.outbound.send(request)
    assert result.status == "sent" and result.attempts == 2
    assert posts == ["/sim_qq/v1/send", "/sim_tg/v1/send"]
    ctx.gate.notify_owner.assert_not_called()


@pytest.mark.parametrize("fallback", ["sim_tg:owner-direct", "console:owner"])
@pytest.mark.parametrize("confirmed", [True, False])
async def test_important_wechat_offline_falls_back_only_if_confirmed(ctx, make_send, adapter, monkeypatch,
                                                                fallback, confirmed):
    request = make_send(target=OwnerTarget(owner_tier="important"), kind="notify_owner")
    ctx.config.current.runtime.retries = 0
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda _: ["sim_wechat:owner-direct", fallback])
    wire = []

    def handle(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        wire.append((req.method, req.url.path))
        if req.url.path.startswith("/sim_wechat/"):
            headers = {"X-Hypo-Send-Outcome": "not_sent"} if confirmed else {}
            return httpx.Response(503, headers=headers,
                json={"code": "unavailable", "message": "微信账号离线", "retryable": not confirmed})
        return httpx.Response(200, json={"channel_message_id": "fallback"})

    adapter(handle)
    result = await ctx.outbound.send(request)
    assert result.status == ("sent" if confirmed else "unknown")
    assert result.attempts == (2 if confirmed else 1)
    assert ctx.store.get_send_route(request.id) == (fallback if confirmed else "sim_wechat:owner-direct")
    assert wire[0] == ("POST", "/sim_wechat/v1/send")
    assert any(method == "GET" for method, _ in wire) == (not confirmed)
    if confirmed:
        entry = [item for item in ctx.store.journal.list(module="A4") if item.refs.snd_id == request.id][-1]
        if fallback == "console:owner":
            assert entry.outcome == "failed"
            assert entry.detail["degraded"] is True
            assert entry.detail["fallback_from"] == ["sim_wechat"]
        else:
            assert entry.outcome == "ok" and "degraded" not in entry.detail


async def test_adapter_capabilities_expire_and_are_invalidated_by_transport_failure(
        ctx, make_send, adapter, monkeypatch):
    from hypo_agent.outbound import engine

    tick = 100
    monkeypatch.setattr(engine, "monotonic", lambda: tick)
    ctx.config.current.runtime.retries = 0
    methods = []
    down = False

    def handle(req):
        methods.append(req.method)
        if req.method == "GET":
            return httpx.Response(200, json={"can_send": True})
        if down:
            raise httpx.ConnectError("test adapter down")
        return httpx.Response(200, json={"channel_message_id": "message"})

    adapter(handle)
    assert (await ctx.outbound.send(make_send())).status == "sent"
    tick += 59
    assert (await ctx.outbound.send(make_send())).status == "sent"
    assert methods == ["GET", "POST", "POST"]
    tick += 1
    assert (await ctx.outbound.send(make_send())).status == "sent"
    down = True
    assert (await ctx.outbound.send(make_send())).status == "failed"
    down = False
    assert (await ctx.outbound.send(make_send())).status == "sent"
    assert methods == ["GET", "POST", "POST", "GET", "POST", "POST", "GET", "POST"]


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_succeeds", [True, False])
async def test_notify_owner_retries_primary_transient_unavailable_once_before_fallback(
        ctx, make_send, adapter, monkeypatch, retry_succeeds):
    import asyncio
    request = make_send(target=OwnerTarget(owner_tier="important"), kind="notify_owner")
    ctx.config.current.runtime.retries = 0
    ctx.config.current.runtime.retry_interval_s = 10
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda _: ["sim_wechat:owner-direct", "sim_tg:owner-direct"])
    sleeps = []
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr("hypo_agent.outbound.engine.asyncio.sleep", fake_sleep)
    posts = []
    wechat_calls = 0

    def handle(req):
        nonlocal wechat_calls
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        posts.append(req.url.path)
        if req.url.path.startswith("/sim_wechat/"):
            wechat_calls += 1
            if wechat_calls == 1 or not retry_succeeds:
                return httpx.Response(
                    503,
                    headers={"X-Hypo-Send-Outcome": "not_sent"},
                    json={"code": "unavailable", "message": "临时连接断开", "retryable": True},
                )
            return httpx.Response(200, json={"channel_message_id": "wechat-retried"})
        return httpx.Response(200, json={"channel_message_id": "tg-fallback"})

    adapter(handle)
    result = await ctx.outbound.send(request)
    assert result.status == "sent"
    assert sleeps == [1.5]
    if retry_succeeds:
        assert result.attempts == 2
        assert posts == ["/sim_wechat/v1/send", "/sim_wechat/v1/send"]
        assert ctx.store.get_send_route(request.id) == "sim_wechat:owner-direct"
    else:
        assert result.attempts == 3
        assert posts == ["/sim_wechat/v1/send", "/sim_wechat/v1/send", "/sim_tg/v1/send"]
        assert ctx.store.get_send_route(request.id) == "sim_tg:owner-direct"


@pytest.mark.parametrize("code,message,expected", [("unavailable", "微信确认未发送 auth_required", "微信登录失效了，需要重新扫码"), ("unauthorized", "其他渠道", "渠道登录失效了"), ("unavailable", "微信登录已失效", "微信登录失效了，需要重新扫码")])
def test_plain_login_failure(code, message, expected):
    from hypo_agent.outbound.engine import plain_send_failure
    from hypo_agent.schema import AgentError
    assert plain_send_failure(AgentError(code, message).error) == expected


@pytest.mark.parametrize("next_failure", [False, True])
async def test_partial_retry_stays_on_original_channel_even_after_connection_loss(
        ctx, make_send, adapter, monkeypatch, next_failure):
    import json

    request = make_send(target=OwnerTarget(owner_tier="important"), kind="notify_owner")
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda _: ["sim_qq:owner-direct", "sim_tg:owner-direct"])
    posts = []

    def handle(req):
        assert req.url.path.startswith("/sim_qq/")
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        if req.method == "GET":
            assert req.url.path.endswith("/" + request.id)
            return httpx.Response(409, json={"code": "duplicate", "message": "部分送达", "retryable": True})
        posts.append(json.loads(req.content)["snd_id"])
        if len(posts) == 1:
            return httpx.Response(429, json={"code": "rate_limited", "message": "限流", "retryable": True})
        if next_failure and len(posts) == 2:
            raise httpx.ConnectError("offline")
        return httpx.Response(200, json={"channel_message_id": "complete"})

    adapter(handle)
    result = await ctx.outbound.send(request)
    assert result.status == "sent"
    assert posts == [request.id] * (3 if next_failure else 2)
    assert ctx.store.get_send_route(request.id) == "sim_qq:owner-direct"
