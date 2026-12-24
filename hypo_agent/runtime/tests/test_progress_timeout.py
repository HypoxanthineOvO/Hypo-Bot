import asyncio
import pytest
from hypo_agent.schema import SessionEvent
from hypo_agent.runtime.tests.test_contract import delivery, settled


@pytest.mark.asyncio
async def test_active_delivery_extends_past_idle_timeout(ctx, monkeypatch):
    node = ctx.nodes.director()
    ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    node.session_ref = ref
    ctx.store.nodes.put(node)
    item = delivery(ctx, node)

    item.expect = "note"  # This session emits progress and completes without a reply.
    produced: list[SessionEvent] = []

    async def fake_submit(session_ref, dlv):
        async def emit():
            for seq in (1, 2, 3):
                await asyncio.sleep(0.015)
                produced.append(SessionEvent(
                    session_ref=session_ref, seq=seq, type="text", dlv_id=dlv.id, data={"text": f"step {seq}"}))
            await asyncio.sleep(0.015)
            produced.append(SessionEvent(session_ref=session_ref, seq=4, type="turn_end", dlv_id=dlv.id))

        asyncio.create_task(emit())

    async def fake_events(session_ref, after_seq):
        for event in list(produced):
            if event.seq > after_seq:
                yield event

    monkeypatch.setattr(ctx.runtime, "submit", fake_submit)
    monkeypatch.setattr(ctx.runtime, "events", fake_events)
    ctx.config.current.runtime.delivery_timeout_s = 0.04

    try:
        await ctx.runtime.deliver(item)
        saved = await settled(ctx, ctx.runtime, item)
        assert saved.status == "finished"
    finally:
        await ctx.runtime.stop()


@pytest.mark.asyncio
async def test_silent_delivery_times_out_at_idle_limit(ctx, monkeypatch):
    node = ctx.nodes.director()
    ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    node.session_ref = ref
    ctx.store.nodes.put(node)
    item = delivery(ctx, node)

    async def fake_submit(session_ref, dlv):
        return None

    async def empty_events(session_ref, after_seq):
        if False:
            yield None

    monkeypatch.setattr(ctx.runtime, "submit", fake_submit)
    monkeypatch.setattr(ctx.runtime, "events", empty_events)
    ctx.config.current.runtime.delivery_timeout_s = 0.04

    try:
        await ctx.runtime.deliver(item)
        saved = await settled(ctx, ctx.runtime, item)
        assert saved.status == "failed"
        assert saved.last_error is not None and saved.last_error.code == "timeout"
    finally:
        await ctx.runtime.stop()


@pytest.mark.parametrize("case", ["running_worker", "owner_replied", "truly_unhandled"])
async def test_director_failure_notify_respects_worker_and_owner_reply(ctx, monkeypatch, case):
    from unittest.mock import AsyncMock
    from hypo_agent.schema import Event, Executor, PlaceTarget, SendContent, SendRequest, Task, new_id

    node = ctx.nodes.director()
    dlv = delivery(ctx, node)
    dlv.events = [Event(
        id=new_id("evt"), bat_id=dlv.trace_id, kind="message", dedup_key="console:owner:timeout",
        channel_id="console", from_self=False, sender={"account": "console-owner", "display_name": "本人"},
        content=[{"type": "text", "text": "帮我查一下目录"}], occurred_at=ctx.now(), received_at=ctx.now(),
    )]
    notify = AsyncMock()
    monkeypatch.setattr(ctx.gate, "notify_owner", notify)

    if case == "running_worker":
        ctx.store.tasks.put(Task(
            id=new_id("tsk"), trace_id=dlv.trace_id, owner_node=node.id, title="后台核查",
            brief="查询目录", executor=Executor(kind="codex"), status="running", updated_at=ctx.now(),
        ))
    elif case == "owner_replied":
        ctx.store.sends.put(SendRequest(
            id=new_id("snd"), trace_id=dlv.trace_id, dlv_id=dlv.id, from_node=node.id, kind="say",
            target=PlaceTarget(place=dlv.reply_place), content=[SendContent(type="text", text="已帮你安排")],
            content_hash="h", status="sent",
        ))

    await ctx.runtime._notify(dlv)
    if case == "truly_unhandled":
        notify.assert_awaited_once()
        assert "漏回了" in notify.await_args.args[1]
    else:
        notify.assert_not_called()


async def test_internal_text_and_owner_notice_do_not_count_as_original_reply(ctx, caplog, monkeypatch):
    from hypo_agent.console.summaries import result_of
    from hypo_agent.schema import Batch, OwnerTarget, SendContent, SendRequest

    runtime = ctx.runtime
    node = ctx.nodes.director()
    item = delivery(ctx, node)
    item.reply_place = "sim_qq:peer"
    item.status = "submitted"
    ctx.store.deliveries.put(item)
    notice = SendRequest(id="snd_fixture_notice", trace_id=item.trace_id, dlv_id=item.id, from_node=node.id,
        kind="notify_owner", target=OwnerTarget(owner_tier="info"), content=[SendContent(type="text", text="通知")],
        content_hash="fixture", status="sent")
    ctx.store.sends.put(notice)
    batch = Batch(id=item.trace_id, place_key=item.reply_place, opened_at=ctx.now(), event_ids=[], status="done")

    async def terminal(ref, _):
        yield SessionEvent(session_ref=ref, seq=1, dlv_id=item.id, type="text", data={"text": "仅写内部文字"})
        yield SessionEvent(session_ref=ref, seq=2, dlv_id=item.id, type="turn_end")

    monkeypatch.setattr(runtime, "events", terminal)
    await runtime._consume("text-only-session", node.id)
    saved = ctx.store.deliveries.require(item.id)
    assert saved.status == "failed"
    assert saved.last_error.message == "no_reply_anomaly"
    assert result_of(batch, [saved], [notice], [], []) == "failed"
    assert "no_reply_anomaly" in caplog.text
    assert any(entry.detail.get("reason") == "no_reply_anomaly"
               for entry in ctx.store.journal.list(trace_id=item.trace_id, action="error"))


@pytest.mark.parametrize("mode,expected", [("silent", "record_only"), ("send", "sent"),
    ("tool_error", "failed"), ("inference_error", "failed")])
async def test_optional_chime_terminal_distinguishes_silence_sending_and_errors(ctx, monkeypatch, mode, expected):
    from hypo_agent.console.summaries import result_of
    from hypo_agent.schema import Batch, PlaceTarget, Route, SendContent, SendRequest
    from hypo_agent.switchboard.state import empty_tags

    runtime = ctx.runtime
    node = ctx.nodes.director()
    item = delivery(ctx, node)
    item.reply_place = "sim_qq:project-group"
    item.status, item.submitted_at = "submitted", ctx.now()
    item.tags = empty_tags()
    item.tags.route = Route(action="director", node_id=node.id, reason="可选插话", reason_code="group_chime_in")
    item.tags.chime_in = "tech_nudge"
    ctx.store.deliveries.put(item)
    batch = Batch(id=item.trace_id, place_key=item.reply_place, opened_at=ctx.now(), event_ids=[], status="routed",
                  tags=item.tags)
    ctx.store.batches.put(batch)
    if mode == "send":
        ctx.store.sends.put(SendRequest(id="snd_fixture", trace_id=item.trace_id, dlv_id=item.id, from_node=node.id,
            kind="say", target=PlaceTarget(place=item.reply_place), content=[SendContent(type="text", text="补充")],
            content_hash="fixture", status="sent"))

    async def terminal(ref, _):
        if mode == "tool_error":
            yield SessionEvent(session_ref=ref, seq=1, dlv_id=item.id, type="tool_call",
                               data={"name": "archive.read", "arguments": {}, "tool_call_id": "broken"})
        yield SessionEvent(session_ref=ref, seq=2, dlv_id=item.id,
                           type="error" if mode == "inference_error" else "turn_end")

    monkeypatch.setattr(runtime, "events", terminal)
    ref = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    await runtime._consume(ref, node.id)
    saved = ctx.store.deliveries.require(item.id)
    assert (saved.status, saved.last_error is None) == (
        ("failed", False) if expected == "failed" else ("finished", True))
    assert not saved.last_error or saved.last_error.message != "no_reply_anomaly"
    batch = ctx.store.batches.require(batch.id)
    assert result_of(batch, [saved], ctx.store.sends.list(dlv_id=item.id), [], []) == expected
    journal = ctx.store.journal.list(trace_id=item.trace_id)
    assert any("本轮保持静默" in entry.summary for entry in journal) is (mode == "silent")
    assert len(ctx.store.deliveries.list(trace_id=item.trace_id)) == 1
