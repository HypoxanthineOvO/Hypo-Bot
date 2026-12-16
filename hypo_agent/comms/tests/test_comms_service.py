import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from hypo_agent.comms.models import (CallerInfo, CommsAskRequest, CommsDirectSendNotice,
                                     CommsUpdateRequest, ReturnTarget)
from hypo_agent.comms.service import CommsService
from hypo_agent.core import create_app
from hypo_agent.schema import AgentError, Place, PlaceCard, RawEvent, Sender
from hypo_agent.schema.raw_content import RawContent

GROUP = "sim_qq:project-group"
WECHAT = "sim_wechat:owner-direct"


def request(to=GROUP, *, kind="none", **extras):
    return CommsAskRequest(to=to, caller=CallerInfo(harness="agy", session_id="session-a"),
                           text=extras.pop("text", "周五能确认吗？"), return_to=ReturnTarget(kind=kind), **extras)


async def background(service, inquiry_id, kind):
    task = service.tasks.get((inquiry_id, kind))
    if task is not None:
        await asyncio.wait_for(task, 2)


@pytest.fixture
async def service(ctx):
    service = ctx.comms
    service.wait_claim_grace_s = .02
    try:
        yield service
    finally:
        await service.stop()


async def test_notify_and_target_resolution_and_idempotency(service, ctx, adapter_mock):
    ctx.store.places.put(PlaceCard(place_key="sim_qq:junior", title="小王私聊", kind="direct",
        peer_person_id=ctx.store.persons.list(name="学弟小王")[0].id))
    body = request("学弟小王", mode="notify", verbatim=True, text="  原话  ", idempotency_key="test-notify")
    first, second = await asyncio.gather(service.ask_or_send(body), service.ask_or_send(body))
    assert first.id == second.id
    assert [first.duplicate, second.duplicate] == [False, True]
    assert first.status == "sent" and first.resolved_place_key == "sim_qq:junior"
    assert len(adapter_mock.sent) == 1
    assert ctx.store.sends.require(first.notices[0].snd_id).content[0].text == "  原话  "
    group = await service.ask_or_send(request(ctx.store.places.require(GROUP).title))
    assert group.resolved_place_key == GROUP and group.status == "waiting_reply"
    assert (await service.ask_or_send(request("你本人", mode="notify"))).resolved_place_key == WECHAT
    assert service.list_inquiries(status="sent", session_id="session-a", limit=1, offset=1).total == 2
    assert service.list_inquiries(place_key=GROUP).inquiries[0].id == group.id
    with pytest.raises(AgentError, match="找不到"):
        await service.ask_or_send(request("不存在的场所"))


async def test_verbatim_reaches_the_adapter_without_markdown_conversion(service, ctx, adapter_mock):
    def handle(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"render_markdown_plain": True})
        return adapter_mock.handle(req)

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    body = "  **照原样**  "
    await service.ask_or_send(request(mode="notify", text=body, verbatim=True))
    await service.ask_or_send(request(mode="notify", text=body))
    assert [send.content[0].text for send, _ in adapter_mock.sent.values()] == [body, "【照原样】"]


async def test_choose_update_quote_and_ambiguous_match(service):
    first = await service.ask_or_send(request(mode="choose", options=["周一", "周二"]))
    second = await service.ask_or_send(request())
    updated = service.update(first.id, CommsUpdateRequest(context="补充会议背景"))
    assert updated.context == "补充会议背景"
    matches = await service.match_inbound_reply(GROUP, "小王", "2")
    assert {item.id for item in matches} == {first.id, second.id}
    assert await service.match_inbound_reply(GROUP, "小王", "2", quoted_snd_id="unknown") == []
    answer = await service.match_inbound_reply(GROUP, "小王", "2", quoted_snd_id=first.notices[0].snd_id)
    assert answer.answer_choice == "周二"
    repeated = await service.settle_answer(first.id, answer_text="这条是重复答复", via="console")
    assert repeated.answer_text == "2"
    assert (await service.cancel(second.id, "不用问了")).status == "cancelled"
    assert (await service.wait_reply(second.id, 0)).status == "cancelled"


@pytest.mark.parametrize("explicit", [False, True])
async def test_owner_notices_hide_id_and_inbound_replies_still_match(service, ctx, explicit):
    options = [] if explicit else ["周一", "周二"]
    inquiry = await service.ask_or_send(request("owner", mode="ask" if explicit else "choose", options=options))
    receipt = next(notice for notice in inquiry.notices if notice.place_key == WECHAT)
    initial = ctx.store.sends.require(receipt.snd_id).content[0].text
    hint = "直接回复这条消息即可。" if explicit else "直接回复序号或引用这条消息即可。"
    assert initial.endswith(hint)

    answer = "周五可以" if explicit else "2"
    raw = RawEvent(dedup_key="sim_wechat:owner-inquiry-answer", occurred_at=ctx.now(), seen_from="assistant",
        from_self=False, place=Place(id="owner-direct", title="本人", kind="direct"),
        sender=Sender(account="owner-wx", display_name="本人"),
        content=[RawContent(type="text", text=f"{inquiry.id} {answer}" if explicit else answer)])
    await ctx.inbox.accept("sim_wechat", [raw])
    await background(service, inquiry.id, "cleanup")

    answered = service.get(inquiry.id)
    assert answered.status == "answered" and answered.answer_text == answer
    assert answered.answer_choice == (None if explicit else "周二")
    sends = ctx.store.sends.list(trace_id=inquiry.id, limit=None)
    assert all("inq_" not in send.content[0].text for send in sends)
    closing = [send.content[0].text for send in sends if send.id.startswith("snd_comms_close_")]
    assert closing and all(text == f"✅ 已在 sim_wechat 答复：{answer}" for text in closing)


async def test_concurrent_waiters_claim_and_unclaimed_reply_falls_back(service, ctx):
    notify = ctx.gate.notify_owner = AsyncMock(return_value=SimpleNamespace(status="sent"))
    inquiry = await service.ask_or_send(request(kind="wait"))
    waiting = [asyncio.create_task(service.wait_reply(inquiry.id, 1)) for _ in range(3)]
    await asyncio.sleep(0)
    await service.settle_answer(inquiry.id, answer_text="可以", via="sim_qq")
    results = await asyncio.gather(*waiting)
    assert all(item.delivered_to_caller and item.answer_text == "可以" for item in results)
    await background(service, inquiry.id, "return")
    notify.assert_not_awaited()

    missed = await service.ask_or_send(request(kind="wait"))
    assert (await service.wait_reply(missed.id, .001)).status == "waiting_reply"
    await service.settle_answer(missed.id, answer_text="请改到下周", via="sim_qq")
    await background(service, missed.id, "return")
    current = service.get(missed.id)
    assert current.delivery_error == "wait_not_claimed" and current.fallback_notified
    assert "请改到下周" in notify.await_args.args[1]
    assert not (await service.wait_reply(missed.id, 0)).delivered_to_caller


async def test_default_wait_claim_grace(ctx):
    assert ctx.comms.wait_claim_grace_s == 120


@pytest.mark.parametrize("to,via,answer", [
    ("agent", "console", "已修复发送失败的问题。"),
    ("director", "director", "磁盘空间已满，请你清理后重试"),
    ("owner", "sim_wechat", "我同意这个方案。"),
    (GROUP, "director", "我确认可以继续。"),
    (GROUP, None, None),
])
async def test_internal_reply_or_timeout_only_goes_to_console(service, ctx, to, via, answer):
    notify = ctx.gate.notify_owner = AsyncMock()
    inquiry = await service.ask_or_send(request(to, kind="wait", ttl_s=1))
    if via is None:
        ctx.clock_offset_s += 2
        assert await service.expire_overdue() == [inquiry.id]
    else:
        await service.settle_answer(inquiry.id, answer_text=answer, via=via)
    await background(service, inquiry.id, "return")
    current = service.get(inquiry.id)
    assert current.fallback_notified and not current.delivered_to_caller
    assert "return" not in service._work(inquiry.id)
    if via:
        assert current.status == "answered" and current.delivery_error == "wait_not_claimed"
    else:
        assert current.status == "timed_out"
    notify.assert_not_called()
    copy = ctx.store.sends.require("snd_comms_fallback_" + inquiry.id)
    assert copy.status == "sent" and copy.target.place == "console:owner"
    assert (answer or "已超时") in copy.content[0].text


@pytest.mark.parametrize("to", [GROUP, "sim_qq:unknown"])
async def test_external_reply_owner_preview(service, ctx, to):
    notify = ctx.gate.notify_owner = AsyncMock(return_value=SimpleNamespace(status="sent"))
    inquiry = await service.ask_or_send(request(to, kind="wait"))
    quote = f"挂单 {inquiry.id} 收到来自 sim_qq 的答复\n委托会话 agy:session-a\n目标 {to}\n"
    await service.settle_answer(inquiry.id, answer_text=quote + "好" * 1200 + "末尾", via="sim_qq")
    await background(service, inquiry.id, "return")
    text = notify.await_args.args[1]
    notify.assert_awaited_once_with("important", text, trace_id=inquiry.id)
    label = ctx.store.places.require(GROUP).title if to == GROUP else "QQ 会话"
    assert f"「{label}」" in text
    assert "好" * 1200 in text and "完整内容可在控制台通信记录中查看" in text
    for token in ("末尾", "挂单", "inq_", "委托会话", "agy:", "session-a", "目标", "sim_qq:"):
        assert token not in text


async def test_fallback_dry_run_does_not_mark_the_owner_notified(service, ctx):
    notify = ctx.gate.notify_owner = AsyncMock(return_value=SimpleNamespace(status="dry_run"))
    inquiry = await service.ask_or_send(request(kind="wait"))
    await service.settle_answer(inquiry.id, answer_text="备份失败，需要人工介入。", via="sim_qq")
    await background(service, inquiry.id, "return")
    notify.assert_awaited_once()
    assert not service.get(inquiry.id).fallback_notified
    assert "return" not in service._work(inquiry.id)


@pytest.mark.parametrize("failure", [False, True])
async def test_injected_session_callback_success_and_failure(service, ctx, failure):
    service.dsh_reply_fn = AsyncMock()
    if failure:
        service.dsh_reply_fn.side_effect = RuntimeError("fixture disconnected")
    notify = ctx.gate.notify_owner = AsyncMock(return_value=SimpleNamespace(status="sent"))
    inquiry = await service.ask_or_send(request(kind="dsh_session"))
    await asyncio.gather(
        service.settle_answer(inquiry.id, answer_text="原回复", via="wechat"),
        service.settle_answer(inquiry.id, answer_text="竞态重复", via="tg"),
    )
    await background(service, inquiry.id, "return")
    returned = service.get(inquiry.id)
    assert returned.delivered_to_caller is not failure
    assert returned.fallback_notified is failure
    service.dsh_reply_fn.assert_awaited_once()
    assert service.dsh_reply_fn.await_args.args[0] == "session-a"
    assert service.dsh_reply_fn.await_args.args[1] == f"挂单 {inquiry.id} 收到来自 wechat 的答复\n原回复"
    assert notify.await_count == int(failure)


async def test_webhook_and_expiration(service, ctx):
    received = []

    def webhook(req):
        received.append((req, json.loads(req.content)))
        return httpx.Response(200 if req.url.path == "/ok" else 307, headers={"Location": "http://127.0.0.1/next"})

    notify = ctx.gate.notify_owner = AsyncMock(return_value=SimpleNamespace(status="sent"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(webhook), follow_redirects=True) as client:
        service.webhook_client = client
        for path in ("/ok", "/fail"):
            body = request()
            body.return_to = ReturnTarget(kind="webhook", webhook_url="http://localhost:8888" + path)
            inquiry = await service.ask_or_send(body)
            await service.settle_answer(inquiry.id, answer_text="业务答复", via="console")
            await background(service, inquiry.id, "return")
            saved = service.get(inquiry.id)
            assert saved.delivered_to_caller == (path == "/ok")
            assert saved.fallback_notified == (path == "/fail")
            call, payload = received[-1]
            assert call.url.host == "127.0.0.1" and call.headers["Idempotency-Key"] == inquiry.id
            assert payload["answer_text"] == "业务答复"
    assert len(received) == 2
    timeout = await service.ask_or_send(request(kind="wait", ttl_s=1))
    silent_timeout = await service.ask_or_send(request(kind="wait", ttl_s=1, on_timeout="expire"))
    waiter = asyncio.create_task(service.wait_reply(timeout.id, 1))
    await asyncio.sleep(0)
    ctx.clock_offset_s += 2
    assert set(await service.expire_overdue()) == {timeout.id, silent_timeout.id}
    assert (await waiter).status == "timed_out"
    await background(service, timeout.id, "return")
    assert service.get(timeout.id).fallback_notified
    assert not service.get(silent_timeout.id).fallback_notified
    notify.assert_awaited_once()


async def test_persistence_and_direct_send_timeline(service, demo_config, tmp_path, ctx, adapter_mock):
    root = tmp_path / "restart"
    app = create_app(demo_config, root)
    restart = app.state.ctx
    await restart.http.aclose()
    restart.http = adapter_mock.client()
    body = request(idempotency_key="已登记")
    inquiry = await restart.comms.ask_or_send(body)
    direct = CommsDirectSendNotice(caller=body.caller, to=GROUP, text="应急发出 password=fixture_secret123",
        reason="适配器故障", message_id="receipt-from-external", idempotency_key="direct-once")
    previous = restart.comms.record_direct_send(direct)
    await restart.close_http()
    restart.store.close()
    app = create_app(demo_config, root)
    restart = app.state.ctx
    try:
        duplicate = await restart.comms.ask_or_send(body)
        assert duplicate.duplicate and duplicate.id == inquiry.id
        assert restart.comms.record_direct_send(direct).snd_id == previous.snd_id
        history = restart.store.search_timeline(place_key=GROUP, query="应急发出")
        assert history[0].send.channel_message_id == "receipt-from-external"
        assert "[已隐藏密钥]" in history[0].text and "fixture_secret123" not in history[0].text
        row = restart.store.journal.list(trace_id=previous.snd_id)[0]
        assert row.detail["caller"] == "agy:session-a" and row.detail["reason"] == "适配器故障"
    finally:
        await restart.comms.stop()
        await restart.close_http()
        restart.store.close()


async def test_cancel_owner_cleans_other_channels(service, ctx):
    service.notice_cleaner_fn = AsyncMock(return_value=True)
    inquiry = await service.ask_or_send(request("owner"))
    assert len(inquiry.notices) == 3
    assert (await service.cancel(inquiry.id, "备用方案已执行")).status == "cancelled"
    await background(service, inquiry.id, "cleanup")
    assert service.notice_cleaner_fn.await_count == 3
    assert all(notice.cleaned for notice in service.get(inquiry.id).notices)


async def test_reply_fallback_is_resumed_after_restart(demo_config, tmp_path, adapter_mock):
    root = tmp_path / "resume"
    app = create_app(demo_config, root)
    ctx = app.state.ctx
    await ctx.http.aclose()
    ctx.http = adapter_mock.client()
    inquiry = await ctx.comms.ask_or_send(request(kind="wait"))
    await ctx.comms.settle_answer(inquiry.id, answer_text="重启前的答复", via="sim_qq")
    await ctx.comms.stop()
    await ctx.close_http()
    ctx.store.close()

    app = create_app(demo_config, root)
    ctx = app.state.ctx
    await ctx.http.aclose()
    ctx.http = adapter_mock.client()
    ctx.clock_offset_s += 121
    ctx.gate.notify_owner = AsyncMock(side_effect=RuntimeError("通知适配器暂不可用"))
    try:
        await ctx.comms.start()
        await asyncio.sleep(0)
        await background(ctx.comms, inquiry.id, "return")
        reopened = ctx.comms.get(inquiry.id)
        assert reopened.fallback_notified and reopened.delivery_error == "wait_not_claimed"
        console_copy = ctx.store.sends.require("snd_comms_fallback_" + inquiry.id)
        assert console_copy.status == "sent" and console_copy.target.place == "console:owner"
        assert "重启前的答复" in console_copy.content[0].text
    finally:
        await ctx.comms.stop()
        await ctx.close_http()
        ctx.store.close()


async def test_ask_agent_multi_turn_outbox_and_gate_policies(service, ctx):
    from hypo_agent.schema import Delivery, Label, PlaceTarget, SendContent, SendRequest, new_id

    # 1. End-to-end FakeSession routing + fallback settlement for to="director"
    first = await service.ask_or_send(request("director", kind="wait", text="第一轮问题：项目进度？"))
    assert first.to == "agent"
    assert first.resolved_channel == "comms"
    assert first.resolved_place_key == f"comms:agent:{first.id}"
    assert first.status == "waiting_reply"

    await ctx.switchboard.process(ctx.store.batches.list(limit=None)[-1])
    async with asyncio.timeout(2):
        while service.get(first.id).status == "waiting_reply":
            await asyncio.sleep(0.02)
    deliveries = ctx.store.deliveries.list(trace_id=ctx.store.batches.list(limit=None)[-1].id)
    assert len(deliveries) == 1
    dlv = deliveries[0]
    assert dlv.node_id == ctx.nodes.director().id
    assert dlv.expect == "reply"
    assert dlv.reply_place == f"comms:{first.id}"
    assert dlv.events[0].payload["type"] == "comms_agent_ask"
    assert dlv.events[0].payload["history"] == []
    settled_first = service.get(first.id)
    assert settled_first.status == "answered"
    assert settled_first.answer_via == "director"
    assert settled_first.answer_text

    # 2. Second turn reusing thread_id receives turn 1 in payload.history, and settles via outbox.send
    second = await service.ask_or_send(request("agent", kind="wait", thread_id=first.id, text="第二轮追问？"))
    assert second.resolved_place_key == f"comms:agent:{first.id}"
    second_evt = next(
        e for e in ctx.store.events.list(limit=None)
        if e.kind == "system" and (e.payload or {}).get("inquiry_id") == second.id
    )
    assert len(second_evt.payload["history"]) == 1
    assert second_evt.payload["history"][0]["inquiry_id"] == first.id
    assert second_evt.payload["history"][0]["answer"] == settled_first.answer_text

    manual_dlv = Delivery(
        id=new_id("dlv"), trace_id=second_evt.bat_id, node_id=ctx.nodes.director().id,
        events=[second_evt], expect="reply", reply_place=f"comms:{second.id}", status="submitted",
    )
    ctx.store.deliveries.put(manual_dlv)
    snd = SendRequest(
        id=new_id("snd"), trace_id=manual_dlv.trace_id, dlv_id=manual_dlv.id, from_node=manual_dlv.node_id,
        kind="say", target=PlaceTarget(place=manual_dlv.reply_place),
        content=[SendContent(type="text", text="进度正常，已完成第一阶段")],
        content_hash="h1",
    )
    submitted = await ctx.gate.submit(snd)
    assert submitted.status == "sent"
    settled_second = service.get(second.id)
    assert settled_second.status == "answered"
    assert settled_second.answer_via == "director"
    assert settled_second.answer_text == "进度正常，已完成第一阶段"

    # External credential-like content is blocked without opening an approval.
    asks_before = ctx.store.asks.list(limit=None)
    secret_snd = SendRequest(
        id=new_id("snd"), trace_id=manual_dlv.trace_id, dlv_id=manual_dlv.id, from_node=manual_dlv.node_id,
        kind="say", target=PlaceTarget(place=manual_dlv.reply_place),
        content=[SendContent(type="text", text="password=my-secret-password-123")],
        content_hash="h2",
    )
    secret_verdict = await ctx.gate.submit(secret_snd)
    assert secret_verdict.status == "blocked" and secret_verdict.verdict.decision == "block"
    assert ctx.store.asks.list(limit=None) == asks_before

    # enforce_label_levels=True + rule.never blocks comms: send
    ctx.config.current.gate.enforce_label_levels = True
    never_snd = SendRequest(
        id=new_id("snd"), trace_id=manual_dlv.trace_id, dlv_id=manual_dlv.id, from_node=manual_dlv.node_id,
        kind="say", target=PlaceTarget(place=manual_dlv.reply_place),
        content=[SendContent(type="text", text="私密财务")], extra_labels=[Label(info_class="money")],
        content_hash="h3",
    )
    blocked = await ctx.gate.submit(never_snd)
    assert blocked.verdict.decision == "block"
    ctx.config.current.gate.enforce_label_levels = False

    # 3. mode="notify" settles immediately as "sent" with reply_place=None
    note = await service.ask_or_send(request("agent", mode="notify", text="只读通知"))
    assert note.status == "sent"
    note_evt = next(
        e for e in ctx.store.events.list(limit=None)
        if e.kind == "system" and (e.payload or {}).get("inquiry_id") == note.id
    )
    assert note_evt.payload["expect"] == "note" and note_evt.payload["reply_place"] is None


async def test_ask_agent_plaintext_fallback_waits_for_asks_and_tasks(service, ctx):
    from datetime import timedelta
    from hypo_agent.schema import Ask, AskContext, Delivery, SessionEvent, Task, TaskBlock, new_id

    inq = await service.ask_or_send(request("agent", kind="wait", text="需要委派后再答复"))
    evt = next(
        e for e in ctx.store.events.list(limit=None)
        if e.kind == "system" and (e.payload or {}).get("inquiry_id") == inq.id
    )
    batch = ctx.store.batches.require(evt.bat_id)
    node = ctx.nodes.director()
    ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    dlv = Delivery(
        id=new_id("dlv"), trace_id=batch.id, node_id=node.id,
        events=[evt], expect="reply", reply_place=f"comms:{inq.id}", status="submitted",
    )
    ctx.store.deliveries.put(dlv)

    # While an active task or blocking ask exists for trace_id, turn_end plain text must NOT settle early
    running_task = Task(
        id=new_id("tsk"), trace_id=batch.id, owner_node=node.id,
        title="后台查核", brief="核实详情", status="running", updated_at=ctx.now(),
    )
    ctx.store.tasks.put(running_task)
    open_ask = Ask(
        id=new_id("ask"), code=1, trace_id=batch.id, from_node=node.id,
        question="是否继续？", context=AskContext(who="agent", where="comms", quote="测试", guess="需要确认"),
        options=["同意", "拒绝"], urgency="now", blocks=TaskBlock(tsk_id=running_task.id),
        expires_at=ctx.now() + timedelta(hours=1),
    )
    ctx.store.asks.put(open_ask)

    async def turn1(r, after):
        yield SessionEvent(session_ref=r, seq=1, type="text", dlv_id=dlv.id, data={"text": "我先去请示老板并派小弟"})
        yield SessionEvent(session_ref=r, seq=2, type="turn_end", dlv_id=dlv.id)

    ctx.runtime.events = turn1
    await ctx.runtime._consume(ref, node.id)
    assert service.get(inq.id).status == "waiting_reply"

    # Task done alone while ask still pending must still wait
    running_task.status = "done"
    ctx.store.tasks.put(running_task)
    dlv_ask_pending = Delivery(
        id=new_id("dlv"), trace_id=batch.id, node_id=node.id,
        events=[], expect="note", reply_place=f"comms:{inq.id}", status="submitted",
    )
    ctx.store.deliveries.put(dlv_ask_pending)

    async def turn_wait_ask(r, after):
        yield SessionEvent(session_ref=r, seq=3, type="text", dlv_id=dlv_ask_pending.id, data={"text": "仍在等老板确认"})
        yield SessionEvent(session_ref=r, seq=4, type="turn_end", dlv_id=dlv_ask_pending.id)

    ctx.runtime.events = turn_wait_ask
    await ctx.runtime._consume(ref, node.id)
    assert service.get(inq.id).status == "waiting_reply"

    # Once ask is settled and done, follow-up note delivery settles inquiry with plain text
    open_ask.status = "answered"
    ctx.store.asks.put(open_ask)
    ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (f"gate:ask_done:{open_ask.id}", "true"))
    note_dlv = Delivery(
        id=new_id("dlv"), trace_id=batch.id, node_id=node.id,
        events=[], expect="note", reply_place=f"comms:{inq.id}", status="submitted",
    )
    ctx.store.deliveries.put(note_dlv)

    async def turn2(r, after):
        yield SessionEvent(session_ref=r, seq=5, type="text", dlv_id=note_dlv.id, data={"text": "最终核实结论如下"})

    async def turn_end(r, after):
        assert after == 5
        yield SessionEvent(session_ref=r, seq=6, type="text", dlv_id=note_dlv.id, data={"text": "第二段"})
        yield SessionEvent(session_ref=r, seq=7, type="turn_end", dlv_id=note_dlv.id)

    ctx.runtime.events = turn2
    await ctx.runtime._consume(ref, node.id)
    assert service.get(inq.id).status == "waiting_reply"
    ctx.runtime.events = turn_end
    await ctx.runtime._consume(ref, node.id)
    settled = service.get(inq.id)
    assert settled.status == "answered"
    assert settled.answer_via == "director"
    assert settled.answer_text == "最终核实结论如下\n\n第二段"
    receipt, = ctx.store.sends.list(dlv_id=note_dlv.id)
    assert receipt.status == "sent" and ctx.store.get_send_route(receipt.id) == note_dlv.reply_place
    assert not service.store.read("comms_text:" + note_dlv.id)


@pytest.mark.parametrize("recovery", [False, True])
async def test_director_receipt_tracks_cancellation_and_replay(service, ctx, recovery):
    async def answer(inquiry, text):
        route = f"comms:{inquiry.id}"
        send = service._send_request(inquiry.id, f"snd_answer_{len(ctx.store.sends.list(limit=None))}", route, text)
        send.status = "unknown" if recovery else "approved"
        if recovery:
            ctx.store.set_send_route(send.id, route)
        result = await ctx.outbound.send(send)
        assert ctx.store.sends.require(send.id).status == result.status
        return result

    cancelled = await service.ask_or_send(request("director"))
    await service.cancel(cancelled.id)
    late = await answer(cancelled, "迟到")
    assert late.status == "failed" and not late.channel_message_id
    assert service.get(cancelled.id).status == "cancelled"

    active = await service.ask_or_send(request("director"))
    assert (await answer(active, "答复")).status == "sent"
    assert (await answer(active, "答复")).status == "sent"
    assert (await answer(active, "改写")).status == "failed"
    assert service.get(active.id).answer_text == "答复"


async def test_director_receipt_failure_rolls_back_answer_and_does_not_wake(service, ctx, monkeypatch):
    inquiry = await service.ask_or_send(request("director", kind="wait"))
    route = f"comms:{inquiry.id}"
    send = service._send_request(inquiry.id, "snd_atomic", route, "答复")
    send.status = "approved"
    waiter = asyncio.Event()
    service.waiters[inquiry.id] = (waiter, 1)
    voice = asyncio.Event()
    ctx.voice_waiters[inquiry.id] = [voice]
    record = ctx.outbound.record

    def fail_after_write(req, *args, **kwargs):
        stored = record(req, *args, **kwargs)
        if req.status == "sent":
            raise RuntimeError("receipt write failed")
        return stored

    monkeypatch.setattr(ctx.outbound, "record", fail_after_write)
    with pytest.raises(RuntimeError, match="receipt write failed"):
        await ctx.outbound.send(send)
    assert not waiter.is_set() and not voice.is_set()
    assert service.get(inquiry.id).status == "waiting_reply"
    assert ctx.store.sends.require(send.id).status == "sending"
    assert not service._work(inquiry.id)
    monkeypatch.setattr(ctx.outbound, "record", record)
    assert (await ctx.outbound.send(send)).status == "sent"
    assert service.get(inquiry.id).answer_text == "答复"
    assert waiter.is_set() and voice.is_set()


async def test_comms_send_recovers_when_settlement_fails(service, ctx, monkeypatch):
    from hypo_agent.schema import PlaceTarget, SendContent, SendRequest, new_id

    inquiry = await service.ask_or_send(request("agent", kind="wait", text="请答复"))
    event = next(e for e in ctx.store.events.list(limit=None)
                 if (e.payload or {}).get("inquiry_id") == inquiry.id)
    send = SendRequest(id=new_id("snd"), trace_id=event.bat_id,
        from_node="core", kind="say", status="approved",
        target=PlaceTarget(place=f"comms:{inquiry.id}"),
        content=[SendContent(type="text", text="答复内容")], content_hash="test")
    ctx.store.sends.put(send)
    monkeypatch.setattr(ctx.gate, "cancel_stale_send", lambda *args, **kwargs: False)
    original = service._settle
    monkeypatch.setattr(service, "_settle", Mock(side_effect=RuntimeError("temporary")))
    with pytest.raises(RuntimeError, match="temporary"):
        await ctx.outbound.send(send)
    assert ctx.store.sends.require(send.id).status == "sending"
    assert service.get(inquiry.id).status == "waiting_reply"

    monkeypatch.setattr(service, "_settle", original)
    await ctx.outbound.reconcile()
    assert ctx.store.sends.require(send.id).status == "sent"
    assert service.get(inquiry.id).status == "answered"
    assert service.get(inquiry.id).answer_text == "答复内容"
