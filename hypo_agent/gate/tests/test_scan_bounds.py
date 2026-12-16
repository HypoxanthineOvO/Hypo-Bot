import pytest
from hypo_agent.schema import AskOwnerArgs, AskContext, Answer


def question(urgency="now"):
    return AskOwnerArgs(question="需要决定", urgency=urgency, context=AskContext(
        who="助手", where="测试", quote="待办", guess="需要决定"), options=["同意", "拒绝"])


def small_default(monkeypatch, repository):
    original = repository.list
    def bounded(*, limit=2, **kwargs):
        return original(limit=limit, **kwargs)
    monkeypatch.setattr(repository, "list", bounded)


@pytest.mark.asyncio
async def test_resume_decisions_reaches_pending_after_finished_prefix(ctx, monkeypatch):
    asks = [await ctx.gate.ask("system", "core", question(), notify=False) for _ in range(3)]
    for index, ask in enumerate(asks):
        ask.status, ask.answer = "answered", Answer(choice="同意", via="console")
        ctx.store.asks.put(ask)
        if index < 2:
            ctx.gate.meta_put("gate:ask_done:" + ask.id, True)
    small_default(monkeypatch, ctx.store.asks)
    await ctx.gate.resume_decisions()
    assert ctx.gate.meta_get("gate:ask_done:" + asks[-1].id) is True


@pytest.mark.asyncio
async def test_notice_scan_reaches_unsent_after_delivered_prefix(ctx, monkeypatch):
    for _ in range(2):
        await ctx.gate.ask("system", "core", question())
    pending = await ctx.gate.ask("system", "core", question(), notify=False)
    small_default(monkeypatch, ctx.store.asks)
    await ctx.gate.retry_notices()
    notice = ctx.gate.meta_get("gate:ask_notice:" + pending.id)
    assert ctx.store.sends.require(notice["snd_id"]).status == "sent"


@pytest.mark.asyncio
async def test_digest_scan_reaches_unsent_after_finished_prefix(ctx, monkeypatch):
    requests = [await ctx.gate.notify_owner("nightly", text) for text in ("第一条", "第二条", "第三条")]
    for request in requests[:2]:
        item = ctx.store.digest.require(request.id)
        item.sent_at = ctx.now()
        ctx.store.digest.put(item)
        request.status = "sent"
        ctx.store.sends.put(request)
    small_default(monkeypatch, ctx.store.digest)
    result = await ctx.gate.flush_digest("system")
    assert result is not None and result.status == "sent" and "第三条" in result.content[0].text


@pytest.mark.asyncio
async def test_digest_expired_notice_filter_is_not_truncated_by_finished_asks(ctx, monkeypatch):
    for _ in range(2):
        ask = await ctx.gate.ask("system", "core", question(), notify=False)
        await ctx.gate.answer(ask.id, "拒绝", None, "console")
    await ctx.gate.ask("system", "core", question("nightly"))
    ctx.clock_offset_s += ctx.config.current.gate.ask_ttl_s + 1
    small_default(monkeypatch, ctx.store.asks)
    assert await ctx.gate.flush_digest("system") is None


@pytest.mark.asyncio
async def test_new_ask_code_uses_all_history_not_repository_default(ctx, monkeypatch):
    previous = [await ctx.gate.ask("system", "core", question(), notify=False) for _ in range(3)]
    small_default(monkeypatch, ctx.store.asks)
    latest = await ctx.gate.ask("system", "core", question(), notify=False)
    assert latest.code == previous[-1].code + 1
