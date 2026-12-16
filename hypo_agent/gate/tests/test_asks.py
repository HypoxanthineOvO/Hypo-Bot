import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from hypo_agent.console.actions import answer as console_answer
from hypo_agent.gate.asks import _is_owner_approval
from hypo_agent.schema import *
from hypo_agent.gate.tests.test_policy import make_send
from hypo_agent.tools.tests.test_owner_direct_proposals import _make_tags


@pytest.fixture
def note_runtime(sent):
    sent.runtime.deliver = AsyncMock(side_effect=lambda delivery: delivery)
    return sent


async def test_daily_ask_codes_reset_skip_open_codes_and_answer_the_active_ask(note_runtime, monkeypatch):
    ctx = note_runtime
    gate = ctx.gate
    ctx.config.current.gate.ask_code_reset_daily = True
    ctx.config.current.gate.ask_expire_enabled = False
    at = datetime(2026, 11, 29, 15, 59, tzinfo=timezone.utc)
    monkeypatch.setattr(ctx, "now", lambda: at)
    node = ctx.nodes.director()
    trace_id = new_id("bat")
    owner = Event(id=new_id("evt"), kind="message", dedup_key="console:daily-ask", channel_id="console",
                  bat_id=trace_id, sender=Sender(account="console-owner", display_name="本人"),
                  occurred_at=at, received_at=at)
    delivery = Delivery(id=new_id("dlv"), trace_id=trace_id, node_id=node.id,
                        expect="reply", status="submitted", events=[owner], tags=_make_tags(from_owner=True))
    ctx.store.deliveries.put(delivery)
    args = AskOwnerArgs(question="批准吗？", options=["同意", "拒绝"], context=AskContext(
        who="", where="", quote="", guess=""))

    async def ask():
        return await gate.new_ask(delivery.trace_id, node.id, args, notify=False)

    yesterday = await ask()
    assert yesterday.code == 1
    at += timedelta(minutes=1)
    today = await ask()
    assert today.code == 2
    assert gate.meta_get("gate:ask_code_daily") == {"day": "2026-11-30", "last": 2}
    assert (await console_answer(ctx, "#1", "拒绝", None)).ask.id == yesterday.id
    at += timedelta(days=1)
    active = await ask()
    assert active.code == 1 and gate.resolve_ask_id("1") == active.id
    invocation = ToolInvocation(name="ask.answer", dlv_id=delivery.id, tool_call_id="answer-daily",
                                arguments={"ask_id": "#1", "choice": "同意"})
    assert (await ctx.tools.invoke(node.id, invocation))["ask"]["id"] == active.id
    assert ctx.store.asks.require(yesterday.id).answer.choice == "拒绝"
    assert gate.resolve_ask_id("#1") == active.id
    at += timedelta(days=1)
    newer = await ask()
    assert newer.code == 1
    assert (await ctx.tools.invoke(node.id, invocation))["ask"]["id"] == active.id
    assert ctx.store.asks.require(newer.id).status == "open"


async def test_daily_ask_counter_rolls_back_with_ask_and_serializes_creation(ctx):
    ctx.config.current.gate.ask_code_reset_daily = True
    args = AskOwnerArgs(question="批准吗？", options=["同意"], context=AskContext(
        who="", where="", quote="", guess=""))
    with pytest.raises(RuntimeError, match="rollback"):
        with ctx.store.transaction():
            await ctx.gate.new_ask("system", "core", args, notify=False)
            raise RuntimeError("rollback")
    assert ctx.gate.meta_get("gate:ask_code_daily") is None
    assert not ctx.store.asks.list()
    asks = await asyncio.gather(*(ctx.gate.new_ask("system", "core", args, notify=False) for _ in range(4)))
    assert sorted(ask.code for ask in asks) == [1, 2, 3, 4]


@pytest.mark.parametrize("choice", [
    "保持静默", "先静默旁听，不发言", "静默旁听", "不发言", "暂不发言", "仅旁听", "只旁听",
    "先不放行", "暂不放行", "只看不说", "quiet", "silent", "mute", "2. 先静默",
])
async def test_passive_choice_is_not_owner_approval(note_runtime, choice):
    ctx = note_runtime
    args = AskOwnerArgs(question="这个群怎么设置？", options=["放行并可主动插话", choice],
                        context=AskContext(who="", where="", quote="", guess=""))
    ask = await ctx.gate.new_ask("system", ctx.nodes.director().id, args, notify=False)
    answered = await ctx.gate.answer(ask.id, choice, None, "chat")
    assert _is_owner_approval(answered, selected_option=True) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("via,choice,status", [("chat", "同意", "sent"),
    ("console", "同意", "sent"), ("chat", "拒绝", "blocked"), ("console", "拒绝", "blocked")])
async def test_ask_send_full_roundtrip(note_runtime, make_send, via, choice, status):
    ctx = note_runtime
    request = await ctx.gate.submit(make_send(["unclassified"]))
    ask = ctx.store.asks.require(request.verdict.ask_id)
    assert ask.blocks.snd_id == request.id and ask.status == "open" and ask.code > 0
    notification = next(s for s in ctx.store.sends.list() if s.kind == "notify_owner")
    text = notification.content[0].text
    assert text.splitlines()[0] == f"[#{ask.code}] 这条可以发出去吗？"
    assert "准备发送：" in text and f"回「{ask.code} 同意/拒绝」就行" in text
    assert "没有可引用的原话" not in text
    assert notification.target.owner_tier == "important" and notification.status == "sent"
    # 授权后不重新检查，即使配置仍禁止，按这次答复发送。
    ctx.gate.verdict = AsyncMock(side_effect=AssertionError("不应重新裁决"))
    answered = await ctx.gate.answer(ask.id, choice, "本次处理", via)
    assert answered.status == "answered" and answered.answer.via == via
    assert ctx.store.sends.require(request.id).status == status
    assert ctx.store.sends.require(request.id).verdict.decided_by == "owner"
    note = ctx.runtime.deliver.call_args.args[0]
    assert note.expect == "note" and note.node_id == request.from_node
    assert note.facts["result"]["status"] == status
    await ctx.gate.answer(ask.id, choice, None, via)
    assert ctx.runtime.deliver.await_count == 1


@pytest.mark.asyncio
async def test_expiry_denies_and_late_answer_cannot_execute(note_runtime, make_send):
    ctx = note_runtime
    request = await ctx.gate.submit(make_send(["unclassified"]))
    ask = ctx.store.asks.require(request.verdict.ask_id)
    assert (await ctx.gate.expire(ask.id)).status == "open"
    ctx.clock_offset_s += ctx.config.current.gate.ask_ttl_s + 1
    answer = await ctx.gate.answer(ask.id, "同意", None, "console")
    assert answer.status == "expired"
    assert ctx.store.sends.require(request.id).status == "blocked"
    await ctx.gate.expire(ask.id)
    assert ctx.runtime.deliver.await_count == 1


@pytest.mark.asyncio
async def test_nightly_ask_and_default_expiry(note_runtime, make_send):
    ctx = note_runtime
    request = await ctx.gate.submit(make_send(["unclassified"], deferrable=True))
    ask = ctx.store.asks.require(request.verdict.ask_id)
    assert ask.urgency == "nightly" and ask.default_option is None
    assert any(s.status == "deferred" for s in ctx.store.sends.list())
    args = AskOwnerArgs(question="选哪个标题？", context=AskContext(who="助手", where="文稿", quote="标题", guess="可随时改"),
                        options=["短标题", "长标题"], default_option="短标题")
    own = await ctx.gate.ask("system", "core", args)
    ctx.clock_offset_s += ctx.config.current.gate.ask_ttl_s + 1
    expired = await ctx.gate.expire(own.id)
    assert expired.status == "expired" and expired.answer.choice == "短标题"
    assert ctx.runtime.deliver.await_count == 0


@pytest.mark.asyncio
async def test_hooks_run_after_resume_before_note(note_runtime):
    ctx = note_runtime
    order = []
    call = CapCall(id=new_id("cap"), trace_id="system", dlv_id=new_id("dlv"),
        from_node=ctx.nodes.director().id, capability_id="test", args={"action": "publish"}, status="received")
    ctx.store.cap_calls.put(call)
    async def resume(cap_id, approved):
        order.append(("resume", approved))
        stored = ctx.store.cap_calls.require(cap_id)
        stored.status = "ok" if approved else "denied"
        return ctx.store.cap_calls.put(stored)
    async def hook(ask):
        order.append(("hook", ask.status))
    async def deliver(delivery):
        order.append(("note", delivery.expect))
        return delivery
    ctx.capability.resume = resume
    ctx.ask_hooks.append(hook)
    ctx.runtime.deliver = deliver
    args = AskOwnerArgs(question="发布吗", context=AskContext(who="助手", where="发布", quote="指定文章", guess="需授权"),
                        options=["同意", "拒绝"])
    ask = await ctx.gate.new_ask("system", call.from_node, args, CapBlock(cap_id=call.id))
    assert ctx.store.cap_calls.require(call.id).status == "waiting_ask"
    await ctx.gate.answer(ask.id, "同意", None, "chat")
    assert order == [("resume", True), ("hook", "answered"), ("note", "note")]


@pytest.mark.asyncio
async def test_blocks_forbid_defaults_and_invalid_answer(note_runtime, make_send):
    ctx = note_runtime
    request = await ctx.gate.submit(make_send(["unclassified"]))
    ask = ctx.store.asks.require(request.verdict.ask_id)
    args = AskOwnerArgs(question="发送吗", context=ask.context, options=["同意", "拒绝"], default_option="同意")
    with pytest.raises(ValueError):
        await ctx.gate.new_ask("system", "core", args, SendBlock(snd_id=request.id))
    for choice, via in (("其他", "console"), ("同意", "untrusted")):
        with pytest.raises(AgentError):
            await ctx.gate.answer(ask.id, choice, None, via)
    assert ctx.store.asks.require(ask.id).status == "open"


@pytest.mark.asyncio
async def test_failed_notice_retries_every_five_minutes_until_expiry(note_runtime):
    ctx = note_runtime
    async def fail(request):
        request.status = "failed"
        return ctx.store.sends.put(request)
    ctx.outbound.send = AsyncMock(side_effect=fail)
    args = AskOwnerArgs(question="处理吗", context=AskContext(who="助手", where="文稿", quote="一份草稿", guess="需决定"),
                        options=["同意", "拒绝"])
    ask = await ctx.gate.ask("system", "core", args)
    assert ctx.outbound.send.await_count == 1
    await ctx.gate.retry_notices()
    assert ctx.outbound.send.await_count == 1
    ctx.clock_offset_s += 301
    await ctx.gate.retry_notices()
    assert ctx.outbound.send.await_count == 2
    ctx.clock_offset_s += ctx.config.current.gate.ask_ttl_s
    await ctx.gate.retry_notices()
    assert ctx.outbound.send.await_count == 2
    assert ctx.store.asks.require(ask.id).status == "open"


async def test_pending_notice_recovery_reuses_persisted_content(sent):
    args = AskOwnerArgs(question="继续吗？", options=["同意"], context=AskContext(who="", where="", quote="", guess=""))
    ask = await sent.gate.new_ask("system", "core", args, notify=False)
    request = sent.gate.owner_request("important", "旧版请示正文", request_id="snd_notice_" + ask.id)
    await sent.gate.submit(request)
    sent.outbound.send = AsyncMock(side_effect=AssertionError("恢复不应重复投递已送达的请示"))
    await sent.gate.send_ask_notice(ask.id)
    assert sent.store.sends.require(request.id).content[0].text == "旧版请示正文"
    assert not sent.gate.meta_get("gate:ask_notice:" + ask.id).get("pending")
    sent.outbound.send.assert_not_awaited()


@pytest.mark.parametrize("first_route_healthy", [True, False])
async def test_same_trace_notices_keep_the_first_successful_channel(ctx, adapter_mock, monkeypatch, first_route_healthy):
    failed_once = False

    def handle(request):
        nonlocal failed_once
        if (not first_route_healthy and not failed_once and request.method == "POST"
                and request.url.path == "/sim_wechat/v1/send"):
            failed_once = True
            return adapter_mock.error(403, "forbidden", "主渠道这一次没有送出")
        return adapter_mock.handle(request)

    args = AskOwnerArgs(question="确认这项操作吗？", options=["同意", "拒绝"],
                        context=AskContext(who="", where="", quote="", guess=""))
    trace_id = new_id("bat")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with monkeypatch.context() as patch:
            patch.setattr(ctx, "http", client)
            first, second = await asyncio.gather(ctx.gate.ask(trace_id, "core", args),
                                                 ctx.gate.ask(trace_id, "core", args))
            independent = await ctx.gate.ask(new_id("bat"), "core", args)

    expected = "sim_wechat:owner-direct" if first_route_healthy else "sim_tg:owner-direct"
    for ask in (first, second):
        notice = ctx.store.sends.require("snd_notice_" + ask.id)
        assert notice.status == "sent" and ctx.store.get_send_route(notice.id) == expected
    assert failed_once is not first_route_healthy
    assert ctx.store.get_send_route("snd_notice_" + independent.id) == "sim_wechat:owner-direct"


@pytest.mark.asyncio
async def test_interrupted_reply_processing_recovers_without_resending(note_runtime, make_send):
    ctx = note_runtime
    request = await ctx.gate.submit(make_send(["unclassified"]))
    ask = ctx.store.asks.require(request.verdict.ask_id)
    sent_before = len([r for r in ctx.store.sends.list() if r.status == "sent"])
    hook = AsyncMock(side_effect=[RuntimeError("模拟回告前中断"), None])
    ctx.ask_hooks.append(hook)
    with pytest.raises(RuntimeError):
        await ctx.gate.answer(ask.id, "同意", None, "console")
    assert ctx.store.asks.require(ask.id).status == "answered"
    assert ctx.store.sends.require(request.id).status == "sent"
    ctx.outbound.send = AsyncMock(side_effect=AssertionError("恢复不能重发已成功的申请"))
    await ctx.gate.resume_decisions()
    assert ctx.runtime.deliver.await_count == 1
    assert len([r for r in ctx.store.sends.list() if r.status == "sent"]) == sent_before + 1
    await ctx.gate.answer(ask.id, "拒绝", None, "chat")
    assert ctx.runtime.deliver.await_count == 1


@pytest.mark.asyncio
async def test_start_stop_owns_and_cancels_its_retry_task(note_runtime):
    await note_runtime.gate.start()
    task = note_runtime.gate.retry_task
    assert task is not None
    await note_runtime.gate.stop()
    assert task.done() and note_runtime.gate.retry_task is None


@pytest.mark.asyncio
async def test_notice_recovery_without_metadata_does_not_send_twice(note_runtime):
    ctx = note_runtime
    ctx.outbound.send = AsyncMock(wraps=ctx.outbound.send)
    args = AskOwnerArgs(question="处理吗", context=AskContext(who="助手", where="文稿", quote="一份草稿", guess="需决定"),
                        options=["同意", "拒绝"])
    ask = await ctx.gate.ask("system", "core", args)
    ctx.gate.meta_put("gate:ask_notice:" + ask.id, None)
    await ctx.gate.retry_notices()
    assert ctx.outbound.send.await_count == 1
    assert ctx.gate.meta_get("gate:ask_notice:" + ask.id)["snd_id"] == "snd_notice_" + ask.id


@pytest.mark.asyncio
async def test_ask_expire_enabled_false_prevents_expiration_and_allows_late_answer(note_runtime):
    ctx = note_runtime
    ctx.config.current.gate.ask_expire_enabled = False
    args = AskOwnerArgs(
        question="是否按这个方案修复？",
        context=AskContext(who="学弟", where="私聊", quote="日志报错", guess="已完成自查，建议调整上游参数"),
        options=["同意", "拒绝"],
    )
    ask = await ctx.gate.ask("system", "nd_facts_infra", args)
    assert ask.status == "open"

    ctx.clock_offset_s += ctx.config.current.gate.ask_ttl_s + 10
    await ctx.duty.run_once()
    assert not any(e.kind == "timer" and (e.payload or {}).get("type") == "ask_expire"
                   for e in ctx.store.events.list(limit=None))
    assert (await ctx.gate.expire(ask.id)).status == "open"

    answered = await ctx.gate.answer(ask.id, "同意", "就这么办", "console")
    assert answered.status == "answered"
    assert answered.answer.choice == "同意"
