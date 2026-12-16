import json
import httpx
import pytest
from hypo_agent.schema import AskOwnerArgs, AskContext, Error
from hypo_agent.gate import build


@pytest.mark.asyncio
@pytest.mark.parametrize("urgency", ["now", "nightly"])
async def test_real_outbound_restarts_failed_notice_budget_after_five_minutes(ctx, adapter_mock, urgency):
    ctx.config.current.runtime.retries = 1
    ctx.config.current.runtime.retry_interval_s = 0
    healthy = False
    posts = []
    def handle(request):
        if request.method == "POST" and request.url.path.endswith("/v1/send"):
            posts.append(json.loads(request.content))
            if not healthy:
                return httpx.Response(503, json=Error(code="unavailable", message="模拟离线", retryable=True).model_dump())
        return adapter_mock.handle(request)
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    ask = await ctx.gate.ask("system", "core", AskOwnerArgs(question="是否处理？", urgency=urgency,
        context=AskContext(who="助手", where="测试", quote="待办", guess="需决定"), options=["同意", "拒绝"]))
    if urgency == "nightly":
        await ctx.gate.flush_digest("system")
    notice = ctx.gate.meta_get("gate:ask_notice:" + ask.id)
    send_id = notice.get("delivery_snd_id", notice["snd_id"])
    failed = ctx.store.sends.require(send_id)
    assert failed.status == "failed" and len(posts) == 2 and failed.attempts == 2
    healthy = True
    ctx.clock_offset_s += 301
    ctx.gate = build(ctx)
    await ctx.gate.retry_notices()
    latest = ctx.store.sends.require(send_id)
    assert latest.status == "sent" and len(posts) == 3
    assert {post["snd_id"] for post in posts} == {send_id}
    assert latest.attempts == 3
    intents = [entry for entry in ctx.store.journal.list() if entry.module == "A4"
        and entry.refs.snd_id == send_id and entry.detail.get("phase") == "intent"]
    assert intents[-1].detail["round"] == 2 and intents[-1].detail["round_attempt"] == 1
    ctx.clock_offset_s += 301
    await ctx.gate.retry_notices()
    assert len(posts) == 3


@pytest.mark.asyncio
async def test_unknown_notice_is_not_given_a_new_round_or_blindly_sent(ctx, adapter_mock):
    ctx.config.current.runtime.retries = 0
    posts = []
    def handle(request):
        if request.method == "POST" and request.url.path.endswith("/v1/send"):
            posts.append(request)
            raise httpx.ReadTimeout("模拟发送结果不明", request=request)
        if "/v1/send/" in request.url.path:
            return httpx.Response(503, json=Error(code="unavailable", message="查询暂不可用", retryable=True).model_dump())
        return adapter_mock.handle(request)
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    ask = await ctx.gate.ask("system", "core", AskOwnerArgs(question="是否处理？",
        context=AskContext(who="助手", where="测试", quote="待办", guess="需决定"), options=["同意", "拒绝"]))
    notice = ctx.gate.meta_get("gate:ask_notice:" + ask.id)
    assert ctx.store.sends.require(notice["snd_id"]).status == "unknown"
    ctx.clock_offset_s += 301
    await ctx.gate.retry_notices()
    assert len(posts) == 1
