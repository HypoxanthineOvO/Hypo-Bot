from unittest.mock import AsyncMock, Mock
import pytest
from hypo_agent.runtime.commentary_hook import schedule_delayed_ack
from hypo_agent.schema import AskOwnerArgs, RawEvent, new_id
from hypo_agent.switchboard.sending import quick_ack
from hypo_agent.switchboard.state import empty_tags, save
from .helpers import accept, mock_effects, pump


@pytest.mark.asyncio
@pytest.mark.parametrize("case,expected", [("direct-task", True), ("direct-chat", False),
    ("group-mention", False), ("unavailable", False), ("stranger", False), ("low-confidence", False)])
async def test_ack_conditions(ctx, case, expected):
    mock_effects(ctx)
    ctx.config.current.routing.quick_ack_text = "我来处理。"
    ctx.config.current.routing.quick_ack_delay_s = 0
    if case == "unavailable":
        ctx.judge.set_available(False)
    if case == "low-confidence":
        ctx.config.current.routing.quick_ack_threshold = .99
    batch = await accept(ctx, text="你好" if case == "direct-chat" else "帮我处理任务",
        channel="sim_wechat", account="other-wx" if case == "stranger" else "owner-wx",
        place="a-group" if case == "group-mention" else "owner-direct",
        kind="group" if case == "group-mention" else "direct", mention=case == "group-mention")
    result = await pump(ctx, batch)
    calls = ctx.gate.submit.call_args_list
    assert bool(calls) == expected
    if expected:
        request = calls[0].args[0]
        assert request.id == f"snd_ack_{batch.id}"
        assert request.from_node == "core" and request.dlv_id is None
        assert request.target.place == batch.place_key
        assert result.tags.route.action == "director"
        # 即使重启后从 B3 再跑，也不会再尝试发送同一条确认。
        result.status, result.stage = "closed", "B3"
        ctx.store.batches.put(result)
        await pump(ctx, result)
        assert ctx.gate.submit.call_count == 1


@pytest.mark.asyncio
async def test_ack_failure_is_journal_only_and_does_not_block_delivery(ctx):
    mock_effects(ctx)
    ctx.config.current.routing.quick_ack_text = "我来处理。"
    ctx.config.current.routing.quick_ack_delay_s = 0
    ctx.gate.submit = AsyncMock(side_effect=RuntimeError("模拟发送失败"))
    batch = await accept(ctx, text="帮我安排任务", channel="sim_wechat", account="owner-wx",
                         place="owner-direct", kind="direct")
    result = await pump(ctx, batch)
    assert result.status == "routed" and ctx.runtime.deliver.call_count == 1
    assert ctx.gate.submit.call_count == 1 and not ctx.gate.notify_owner.called
    rows = ctx.store.journal.list(trace_id=batch.id)
    assert any(j.module == "B4" and j.action == "send" and j.outcome == "failed" for j in rows)


@pytest.mark.parametrize("delay", [0, 10])
async def test_empty_ack_text_skips_send_and_timer(ctx, monkeypatch, delay):
    mock_effects(ctx)
    schedule = AsyncMock()
    monkeypatch.setattr("hypo_agent.switchboard.sending.schedule_delayed_ack", schedule)
    assert ctx.config.current.routing.quick_ack_text == ""
    ctx.config.current.routing.quick_ack_delay_s = delay
    batch = await accept(ctx, text="帮我安排任务", channel="sim_wechat", account="owner-wx",
                         place="owner-direct", kind="direct")
    result = await pump(ctx, batch)
    assert result.status == "routed" and result.tags.matter.category == "task"
    ctx.gate.submit.assert_not_awaited()
    schedule.assert_not_called()


@pytest.mark.parametrize("delay", [0, 10])
@pytest.mark.parametrize("text", ["同意", "拒绝", "选1", "1", "2", "57 同意", "我回了",
                                  "知道了", "好的", "行", "OK！", "不用了", "算了", "好，我知道了",
                                  "使用去年秋季学期补充的完整版", "57 使用去年秋季学期补充的完整版"])
async def test_confirmation_skips_ack_even_when_classified_as_task(ctx, monkeypatch, delay, text):
    mock_effects(ctx)
    schedule = Mock()
    monkeypatch.setattr("hypo_agent.switchboard.sending.schedule_delayed_ack", schedule)
    await ctx.gate.ask("prior_trace", ctx.nodes.director().id,
        AskOwnerArgs(question="用哪一版？", context={"who": "", "where": "", "quote": "", "guess": ""},
                     options=["使用去年秋季学期补充的完整版", "停止"], urgency="now"),
        notify=False)
    ask, = ctx.store.asks.list(status="open")
    ask.code = 57
    ctx.store.asks.put(ask)
    batch = await accept(ctx, text=text, channel="sim_wechat", account="owner-wx",
                         place="owner-direct", kind="direct")
    batch.tags = empty_tags()
    batch.tags.from_owner = batch.tags.to_assistant = True
    batch.tags.matter.category = "task"
    save(ctx, f"judge:{batch.id}:matter", {"confidence": 1})
    ctx.config.current.routing.quick_ack_text = "我来处理。"
    ctx.config.current.routing.quick_ack_delay_s = delay
    await quick_ack(ctx, batch, ctx.config.current)
    schedule_delayed_ack(ctx, batch, ctx.config.current)
    ctx.gate.submit.assert_not_awaited()
    assert schedule.call_count == 0
    assert batch.id not in getattr(ctx, "_delayed_ack_tasks", {})


async def test_free_text_reply_to_open_ask_notice_skips_delayed_ack(ctx, monkeypatch):
    ask = await ctx.gate.ask("prior_trace", ctx.nodes.director().id,
        AskOwnerArgs(question="用哪一版？", context={"who": "", "where": "", "quote": "", "guess": ""},
                     options=["精简版", "完整版"], urgency="now"))
    notice = ctx.store.sends.require(f"snd_notice_{ask.id}")
    channel, place = ctx.config.current.notify.important.channel_id, ctx.config.current.notify.important.place_id
    raw = RawEvent(dedup_key=f"{channel}:{new_id('evt')}", occurred_at=ctx.now(), seen_from="assistant",
        from_self=False, place={"id": place, "kind": "direct", "title": "本人"},
        sender={"account": "owner-wx", "display_name": "本人"}, reply_to=notice.channel_message_id,
        content=[{"type": "text", "text": "我比较倾向用去年会上讨论过的版本"}])
    event, = await ctx.inbox.accept(channel, [raw])
    target = ctx.store.resolve_reply_target(event)
    assert target.ask_id == ask.id
    batch = ctx.store.batches.require(event.bat_id)
    batch.tags = empty_tags()
    batch.tags.from_owner = batch.tags.to_assistant = True
    cfg = ctx.config.current
    cfg.routing.quick_ack_delay_s = 10
    schedule = Mock()
    monkeypatch.setattr("hypo_agent.switchboard.sending.schedule_delayed_ack", schedule)
    await quick_ack(ctx, batch, cfg)
    schedule_delayed_ack(ctx, batch, cfg)
    assert schedule.call_count == 0
    assert batch.id not in getattr(ctx, "_delayed_ack_tasks", {})
