import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock
import pytest
from hypo_agent.schema import AgentError, Batch, Event, Place, PlaceTarget, SendContent, SendRequest, Sender
from hypo_agent.switchboard.sending import owner_place
from hypo_agent.switchboard.state import identify
from .helpers import accept, mock_effects, pump


@pytest.mark.asyncio
async def test_slow_place_does_not_block_another(ctx):
    mock_effects(ctx)
    started, release = asyncio.Event(), asyncio.Event()
    original = ctx.judge.judge_many
    async def judge(question, inputs):
        if inputs.get("text") == "GPU 慢消息":
            started.set()
            await release.wait()
        return await original(question, inputs)
    ctx.judge.judge_many = judge
    slow = await accept(ctx, text="GPU 慢消息")
    await ctx.switchboard.process(slow)
    await asyncio.wait_for(started.wait(), 1)
    fast = await accept(ctx, place="other-group")
    await ctx.switchboard.process(fast)
    try:
        await asyncio.wait_for(asyncio.shield(ctx.switchboard.tasks[fast.place_key]), 1)
        assert ctx.store.batches.require(fast.id).status == "routed"
        assert ctx.store.batches.require(slow.id).status == "closed"
    finally:
        release.set()
        await ctx.switchboard.stop()


async def test_failed_place_and_owner_tasks_are_removed_before_drain_is_restarted(ctx):
    mock_effects(ctx)
    batch = await accept(ctx)
    switchboard = ctx.switchboard

    async def fail():
        raise RuntimeError("temporary")

    place_task = asyncio.create_task(fail())
    owner_task = asyncio.create_task(fail())
    switchboard.tasks.update({batch.place_key: place_task, f"owner:{batch.id}": owner_task})
    await asyncio.wait((place_task, owner_task))
    try:
        await switchboard.process(batch)
        assert list(switchboard.tasks) == [batch.place_key]
        assert switchboard.tasks[batch.place_key] is not place_task
        await asyncio.wait_for(switchboard.tasks[batch.place_key], 2)
        assert ctx.store.batches.require(batch.id).status == "routed"
        failures = [entry for entry in ctx.store.journal.list(trace_id=batch.id) if entry.action == "error"]
        assert len(failures) == 2
        assert all(entry.detail["type"] == "RuntimeError" for entry in failures)
    finally:
        await switchboard.stop()


def test_ack_owner_place_honors_core_private_place_setting(ctx):
    key = "sim_qq:project-group"
    assert not owner_place(ctx, key)
    ctx.config.current.gate.owner_private_places = [key]
    assert owner_place(ctx, key) and ctx.is_owner_place(key)


@pytest.mark.asyncio
async def test_retry_then_success_is_journaled(ctx):
    mock_effects(ctx)
    ctx.config.current.runtime.retry_interval_s = 0
    count = 0
    async def deliver(delivery):
        nonlocal count
        count += 1
        if count <= 2:
            raise AgentError("unavailable", "队列暂时不可用", True)
        return delivery
    ctx.runtime.deliver = AsyncMock(side_effect=deliver)
    batch = await pump(ctx, await accept(ctx))
    assert batch.status == "routed" and batch.attempts == 2
    assert len(ctx.store.deliveries.list(trace_id=batch.id)) == 1
    errors = [j for j in ctx.store.journal.list(trace_id=batch.id) if j.action == "error"]
    assert len(errors) == 2 and all(j.outcome == "failed" for j in errors)


@pytest.mark.asyncio
async def test_exhausted_internal_failure_is_logged_not_sent_to_owner(ctx):
    mock_effects(ctx)
    ctx.config.current.runtime.retries = 0
    ctx.runtime.deliver = AsyncMock(side_effect=AgentError("invalid_request", "判断器返回的答案格式不符", False))
    batch = await pump(ctx, await accept(ctx))
    assert batch.status == "failed" and batch.tags.matter.about_owner == .9
    ctx.gate.notify_owner.assert_not_awaited()
    error, = [j for j in ctx.store.journal.list(trace_id=batch.id) if j.action == "error"]
    assert error.detail == {"code": "invalid_request", "reason": "判断器返回的答案格式不符"}


@pytest.mark.asyncio
async def test_exhausted_failure_on_owner_message_asks_plainly_once(ctx, monkeypatch):
    from hypo_agent.switchboard import processing
    from hypo_agent.switchboard.state import empty_tags
    mock_effects(ctx)
    ctx.config.current.runtime.retries = 0
    batch = await accept(ctx)

    async def broken(_ctx, _batch):
        raise AgentError("invalid_request", "判断器返回的答案格式不符", False)

    monkeypatch.setattr(processing, "pipeline", broken)
    batch.tags = empty_tags()
    batch.tags.from_owner = True
    await processing.run_batch(ctx, batch)
    ctx.gate.notify_owner.assert_awaited_once_with(
        "info", "你刚才在「测试场所」说的话我没处理成，方便的话再发一次。", trace_id=batch.id)
    text = ctx.gate.notify_owner.await_args.args[1]
    assert "判断器" not in text and "格式" not in text


@pytest.mark.asyncio
async def test_owner_mention_is_not_blocked_by_same_place_judge_request(ctx):
    mock_effects(ctx)
    started, release = asyncio.Event(), asyncio.Event()
    original = ctx.judge.judge_many
    async def judge(question, inputs):
        if inputs.get("text") == "GPU 慢消息":
            started.set()
            await release.wait()
        return await original(question, inputs)
    ctx.judge.judge_many = judge
    slow = await accept(ctx, text="GPU 慢消息")
    await ctx.switchboard.process(slow)
    await started.wait()
    ctx.judge.set_available(False)
    owner = await accept(ctx, text="帮我处理", account="owner-qq", mention=True)
    await ctx.switchboard.process(owner)
    try:
        await asyncio.wait_for(ctx.switchboard.tasks[f"owner:{owner.id}"], 1)
        assert ctx.store.batches.require(owner.id).tags.route.action == "director"
        assert ctx.store.batches.require(slow.id).status == "closed"
    finally:
        release.set()
        await ctx.switchboard.stop()


def test_ready_batches_resolve_short_reply_without_timeline_and_reuse_priority(ctx, monkeypatch):
    store = ctx.store
    switchboard = ctx.switchboard
    now = ctx.now()
    place = Place(id="group:history", title="测试群", kind="group")
    target = Event(id="evt_echo", bat_id="bat_history", kind="message",
        dedup_key="sim_qq:group:history:quoted", occurred_at=now - timedelta(days=10), received_at=now,
        channel_id="sim_qq", place=place, seen_from="assistant", from_self=True, disposition="ignored")
    owner = Sender(account="owner-qq", display_name="本人")

    def enqueue(id, at, **kwargs):
        event = Event(id=f"evt_{id}", bat_id=f"bat_{id}", kind="message", dedup_key=f"sim_qq:{id}",
            occurred_at=now, received_at=now, channel_id="sim_qq", place=place, seen_from="assistant",
            from_self=False, sender=owner, **kwargs)
        store.events.put(event)
        store.batches.put(Batch(id=event.bat_id, place_key="sim_qq:group:history",
            event_ids=[event.id], opened_at=at, closed_at=at, status="closed"))
        return event

    head = enqueue("head", now - timedelta(seconds=1))
    reply = enqueue("reply", now, reply_to="quoted")
    another = enqueue("other", now, mentions_owner=True)
    bare = enqueue("bare", now, reply_to="legacy-quoted")

    def no_timeline(*args, **kwargs):
        pytest.fail("ready_batches hydrated a timeline")

    monkeypatch.setattr(store, "_timeline", no_timeline)
    assert [b.id for b in switchboard.ready_batches()[0]] == [head.bat_id]
    store.events.put(target)
    store.sends.put(SendRequest(id="snd_legacy", trace_id=bare.bat_id, from_node="core", kind="say",
        target=PlaceTarget(place="sim_qq:group:history"), content=[SendContent(type="text", text="历史发言")],
        content_hash="legacy", status="sent", channel_message_id="legacy:nested:legacy-quoted"))
    assert all(identify(ctx, reply, fast=True)[1:])
    expected = [head.bat_id, bare.bat_id, reply.bat_id]
    assert [b.id for b in switchboard.ready_batches()[0]] == expected
    statements = []
    store.db.set_trace_callback(statements.append)
    try:
        assert [b.id for b in switchboard.ready_batches()[0]] == expected
    finally:
        store.db.set_trace_callback(None)
    assert not any("FROM events" in sql or "FROM persons" in sql for sql in statements)
    ctx.judge.set_available(False)
    assert [b.id for b in switchboard.ready_batches()[0]] == [head.bat_id, bare.bat_id, another.bat_id, reply.bat_id]
