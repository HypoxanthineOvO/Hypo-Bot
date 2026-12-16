import asyncio
import httpx
import pytest
from unittest.mock import AsyncMock
from hypo_agent.schema import *
from hypo_agent.console.actions import digest as preview
from hypo_agent.gate.tests.test_recipient_v15 import group_context, delivery, request


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["answer", "expire", "close", "answer_without_notice_meta"])
async def test_ended_nightly_ask_removes_its_digest_row_and_preview(group_context, ending):
    ctx, node = group_context
    ctx.runtime.deliver = AsyncMock(side_effect=lambda item: item)
    ctx.runtime.settle_batch = AsyncMock(return_value=None)
    origin = delivery(ctx, node)
    outgoing = request(node, origin)
    outgoing.deferrable = True
    waiting = await ctx.gate.submit(outgoing)
    ask = ctx.store.asks.require(waiting.verdict.ask_id)
    notice_id = ctx.gate.meta_get("gate:ask_notice:" + ask.id)["snd_id"]
    assert notice_id.startswith("snd_notice_ask_") and ctx.store.digest.get(notice_id)
    before = preview(ctx)
    assert len(before.asks) == 1 and before.text.count(ask.question) == 1
    if ending.startswith("answer"):
        if ending == "answer_without_notice_meta":
            ctx.gate.meta_put("gate:ask_notice:" + ask.id, None)
        await ctx.gate.answer(ask.id, "同意", None, "console")
    elif ending == "expire":
        ctx.clock_offset_s += ctx.config.current.gate.ask_ttl_s + 1
        await ctx.gate.expire(ask.id)
    else:
        origin.status = "failed"
        ctx.store.deliveries.put(origin)
        await ctx.gate.close_delivery_asks(origin.id, "处理失败")
    assert ctx.store.digest.get(notice_id) is None
    after = preview(ctx)
    assert not after.items and not after.asks and ask.question not in after.text
    assert await ctx.gate.flush_digest(origin.trace_id) is None
    # 即使已送出的旧汇总仍有文字，本人再答也不能改变已结束对象。
    before_sends = [item.model_dump() for item in ctx.store.sends.list(limit=None)]
    before_ask = ctx.store.asks.require(ask.id).model_dump()
    before_notes = [item.model_dump() for item in ctx.store.deliveries.list(limit=None)]
    for via in ("chat", "console"):
        if ending == "close":
            with pytest.raises(AgentError):
                await ctx.gate.answer(ask.id, "同意", None, via)
        else:
            assert (await ctx.gate.answer(ask.id, "同意", None, via)).model_dump() == before_ask
    assert [item.model_dump() for item in ctx.store.sends.list(limit=None)] == before_sends
    assert [item.model_dump() for item in ctx.store.deliveries.list(limit=None)] == before_notes


@pytest.mark.asyncio
async def test_leaving_deferred_invalidates_digest_in_the_same_transaction(sent, monkeypatch):
    pending = await sent.gate.notify_owner("nightly", "待发的记录")
    original_put = sent.store.sends.put
    def interrupted(item, journal=None):
        saved = original_put(item, journal)
        if item.id == pending.id and item.status == "blocked":
            raise RuntimeError("模拟写入后中断")
        return saved
    monkeypatch.setattr(sent.store.sends, "put", interrupted)
    pending.status = "blocked"
    with pytest.raises(RuntimeError):
        sent.gate.save_send(pending, "E3", "本条记录不再发送")
    assert sent.store.sends.require(pending.id).status == "deferred"
    assert sent.store.digest.get(pending.id)
    monkeypatch.setattr(sent.store.sends, "put", original_put)
    sent.gate.save_send(pending, "E3", "本条记录不再发送")
    assert sent.store.digest.get(pending.id) is None


@pytest.mark.asyncio
async def test_unknown_digest_query_confirmation_is_reconciled_without_another_flush(ctx, adapter_mock):
    healthy, posts = False, []
    def handle(message):
        if message.method == "POST" and message.url.path.endswith("/v1/send"):
            posts.append(message)
            adapter_mock.handle(message)
            raise httpx.ReadTimeout("已发送但回执丢失", request=message)
        if "/v1/send/" in message.url.path and not healthy:
            return httpx.Response(503, json=Error(code="unavailable", message="暂时无法查询").model_dump())
        return adapter_mock.handle(message)
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    ctx.config.current.runtime.retries = 0
    ctx.config.current.runtime.retry_interval_s = 0
    pending = await ctx.gate.notify_owner("nightly", "需要汇总的一条记录")
    aggregate = await ctx.gate.flush_digest("system")
    assert aggregate.status == "unknown" and len(posts) == 1
    healthy = True
    await ctx.outbound.reconcile()
    assert ctx.store.sends.require(aggregate.id).status == "sent"
    await ctx.gate.retry_notices()
    assert ctx.store.sends.require(pending.id).status == "sent"
    assert ctx.store.digest.require(pending.id).sent_at is not None
    assert not preview(ctx).items
    assert await ctx.gate.flush_digest("system") is None and len(posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("has_note", [False, True])
async def test_ask_answer_settles_routed_batch_only_after_result_and_note_are_persisted(group_context, has_note):
    ctx, node = group_context
    origin = delivery(ctx, node)
    ctx.store.batches.put(Batch(id=origin.trace_id, place_key="sim_qq:project-group", event_ids=[],
        opened_at=ctx.now(), closed_at=ctx.now(), status="routed"))
    ctx.runtime.deliver = AsyncMock(side_effect=lambda item: item)
    called = []
    async def settle(trace_id):
        assert not ctx.store.db.in_transaction
        assert ctx.gate.meta_get("gate:ask_done:" + pending.verdict.ask_id) is True
        assert all(ask.status != "open" for ask in ctx.store.asks.list(trace_id=trace_id))
        rows = ctx.store.deliveries.list(trace_id=trace_id, limit=None)
        assert any(item.expect == "note" for item in rows) == has_note
        batch = ctx.store.batches.require(trace_id)
        batch.status = "routed" if any(item.status in ("queued", "submitted") for item in rows) else "done"
        ctx.store.batches.put(batch)
        called.append(trace_id)
        return batch
    # W3 未合入时只隔离批次状态拥有者；出口不能自己改批次。
    ctx.runtime.settle_batch = settle
    outgoing = request(node, origin)
    if not has_note:
        outgoing.from_node = "core"
    pending = await ctx.gate.submit(outgoing)
    assert ctx.store.batches.require(origin.trace_id).status == "routed"
    await ctx.gate.answer(pending.verdict.ask_id, "同意", None, "console")
    assert called == [origin.trace_id]
    assert ctx.store.batches.require(origin.trace_id).status == ("routed" if has_note else "done")


@pytest.mark.asyncio
async def test_real_settle_during_approved_send_waits_for_ask_callback_and_note(ctx):
    node = next(node for node in ctx.store.nodes.list() if "GPU" in node.name)
    node.base_labels, node.seen_labels = [], []
    node.places = ["sim_qq:project-group"]
    ctx.store.nodes.put(node)
    origin = delivery(ctx, node)
    ctx.store.batches.put(Batch(id=origin.trace_id, place_key="sim_qq:project-group", event_ids=[],
        opened_at=ctx.now(), closed_at=ctx.now(), status="routed"))
    deliver_note = ctx.runtime.deliver
    ctx.runtime.deliver = AsyncMock(side_effect=lambda item: item)
    pending = await ctx.gate.submit(request(node, origin))
    ready, release = asyncio.Event(), asyncio.Event()
    send = ctx.outbound.send
    async def paused(item):
        if item.id == pending.id:
            ready.set()
            await release.wait()
        return await send(item)
    ctx.outbound.send = paused
    task = asyncio.create_task(ctx.gate.answer(pending.verdict.ask_id, "同意", None, "console"))
    try:
        await asyncio.wait_for(ready.wait(), 1)
        assert ctx.store.asks.require(pending.verdict.ask_id).status == "answered"
        await ctx.runtime.settle_batch(origin.trace_id)
        assert ctx.store.batches.require(origin.trace_id).status == "routed", "回告尚未落盘时不能先结束批次"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    await task
    assert ctx.gate.meta_get("gate:ask_done:" + pending.verdict.ask_id) is True
    note = ctx.store.deliveries.require("dlv_note_" + pending.verdict.ask_id)
    assert note.status == "queued" and ctx.store.batches.require(origin.trace_id).status == "routed"
    ctx.runtime.deliver = deliver_note
    await deliver_note(note)
    await asyncio.gather(*ctx.runtime.workers.values())
    assert ctx.store.deliveries.require(note.id).status == "finished"
    assert ctx.store.batches.require(origin.trace_id).status == "done"


async def test_pinned_digest_replaces_stale_reminder_and_delivers_remaining_item(ctx, adapter_mock, monkeypatch):
    from hypo_agent.followup.tests.test_followup import say

    question = await say(ctx, account="fixture-peer", place="digest-group", kind="group", text="周五有空吗？")
    node = ctx.nodes.director()
    source = Delivery(id=new_id("dlv"), trace_id=question.bat_id, node_id=node.id, events=[question],
                      expect="reply", reply_place="sim_wechat_owner:digest-group")
    ctx.store.deliveries.put(source)
    stale = ctx.gate.owner_request("nightly", "旧提醒", trace_id=source.trace_id)
    stale.dlv_id = source.id
    await ctx.gate.submit(stale)
    valid = await ctx.gate.notify_owner("nightly", "仍需送出的消息")
    dispatch = ctx.gate.dispatch

    async def pause_before_post(request):
        assert request.id.startswith("snd_digest_")
        return request

    monkeypatch.setattr(ctx.gate, "dispatch", pause_before_post)
    pinned = await ctx.gate.flush_digest("fixture-digest")
    assert pinned.status == "approved" and not adapter_mock.sent
    ctx.clock_offset_s += 1
    await say(ctx, account="fixture-owner", from_self=True, place="digest-group", kind="group",
              reply_to=question.id, text="周五有空")
    monkeypatch.setattr(ctx.gate, "dispatch", dispatch)

    result = await ctx.gate.flush_digest("fixture-digest")
    assert result.id != pinned.id and result.status == "sent"
    body, _ = next(iter(adapter_mock.sent.values()))
    assert "仍需送出的消息" in body.content[0].text and "旧提醒" not in body.content[0].text
    assert ctx.store.sends.require(stale.id).verdict.reason == "owner_already_replied"
    assert ctx.store.sends.require(valid.id).status == "sent"
