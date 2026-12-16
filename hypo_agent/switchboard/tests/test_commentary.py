import asyncio
from unittest.mock import AsyncMock

import pytest

from hypo_agent.outbound.engine import SendEngine
from hypo_agent.runtime.commentary_hook import stop_delayed_acks
from hypo_agent.schema import Error, Executor, PlaceCard, PlaceTarget, SendRequest, Task, ToolInvocation, new_id
from hypo_agent.switchboard.commentary import emit_commentary, owner_private_place, resolve_commentary_place
from hypo_agent.switchboard.sending import quick_ack
from hypo_agent.switchboard.state import load, save
from .helpers import accept, pump


@pytest.fixture
async def routed(ctx, monkeypatch):
    ctx.config.current.routing.quick_ack_text = "我来处理。"
    ctx.config.current.routing.quick_ack_delay_s = .05
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    batch = await accept(ctx, text="帮我安排任务", channel="sim_wechat", account="owner-wx",
                         place="owner-direct", kind="direct")
    batch = await pump(ctx, batch)
    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    delivery.status = "submitted"
    ctx.store.deliveries.put(delivery)
    timer = ctx._delayed_ack_tasks[batch.id]
    try:
        yield batch, delivery, timer
    finally:
        await stop_delayed_acks(ctx)


async def invoke(ctx, delivery, name, args, *, call_id=None):
    return await ctx.tools.invoke(delivery.node_id, ToolInvocation(dlv_id=delivery.id,
        tool_call_id=call_id or name, name=name, arguments=args))


async def test_delayed_ack_fires_once_for_silent_delivery(ctx, routed):
    batch, _, timer = routed
    ack_id = f"snd_ack_{batch.id}"
    assert not ctx.store.sends.get(ack_id)
    await quick_ack(ctx, batch, ctx.config.current)
    assert ctx._delayed_ack_tasks[batch.id] is timer
    await asyncio.wait_for(timer, timeout=1)
    ack = ctx.store.sends.require(ack_id)
    assert ack.status == "sent" and ack.attempts == 1
    assert ack.content[0].text == ctx.config.current.routing.quick_ack_text
    await quick_ack(ctx, batch, ctx.config.current)
    assert batch.id not in ctx._delayed_ack_tasks


@pytest.mark.parametrize("action", ["commentary.say", "say", "file", "ask.owner", "finished", "failed", "stop"])
async def test_delayed_ack_is_cancelled(ctx, routed, monkeypatch, action):
    batch, delivery, timer = routed
    if action == "commentary.say":
        result = await invoke(ctx, delivery, action, {"text": "正在核对任务", "stage": "start"})
        assert result["status"] == "sent"
    elif action in ("say", "file"):
        result = await invoke(ctx, delivery, "outbox.send", {"kind": action,
            "target": {"place": delivery.reply_place}, "content": [{"type": "text", "text": "结果已确认"}]})
        assert result["status"] == "sent"
    elif action == "ask.owner":
        result = await invoke(ctx, delivery, action, {"question": "要继续处理吗？",
            "context": {"who": "本人", "where": "微信", "quote": "安排任务", "guess": "待确认"},
            "options": ["继续", "停止"], "urgency": "nightly"})
        assert ctx.store.asks.get(result["ask_id"])
    elif action == "finished":
        delivery.status, delivery.finished_at = "finished", ctx.now()
        ctx.runtime._finish(delivery)
    elif action == "failed":
        terminate = AsyncMock()
        monkeypatch.setattr(ctx.runtime, "_terminate", terminate)
        error = Error(code="timeout", message="派送超过时限")
        await ctx.runtime._failed(delivery, error)
        terminate.assert_awaited_once_with(delivery, "failed", error)
    else:
        await ctx.runtime.stop()
        assert timer.done()
    await asyncio.gather(timer, return_exceptions=True)
    assert timer.cancelled() and batch.id not in ctx._delayed_ack_tasks
    assert not ctx.store.sends.get(f"snd_ack_{batch.id}")


@pytest.mark.parametrize("signal", ["terminal", "sending", "sent", "dry_run", "commentary", "stopping"])
async def test_timer_rechecks_persisted_activity_before_sending(ctx, routed, signal):
    batch, delivery, timer = routed
    if signal == "terminal":
        delivery.status = "cancelled"
        ctx.store.deliveries.put(delivery)
    elif signal == "commentary":
        save(ctx, f"commentary_state:{batch.id}", {"sent_count": 1})
    elif signal == "stopping":
        ctx.stopping.set()
    else:
        ctx.store.sends.put(SendRequest(id="snd_reply", trace_id=batch.id, dlv_id=delivery.id,
            from_node=delivery.node_id, kind="say", target=PlaceTarget(place=delivery.reply_place),
            content=[], content_hash="test", status=signal))
    await asyncio.wait_for(timer, timeout=1)
    assert not ctx.store.sends.get(f"snd_ack_{batch.id}")


async def test_tool_sends_full_redacted_commentary_and_replays(ctx, routed, adapter_mock, monkeypatch):
    batch, delivery, _ = routed
    original_submit = ctx.gate.submit

    async def submit(request):
        assert ctx.store.depth == 0
        return await original_submit(request)

    monkeypatch.setattr(ctx.gate, "submit", submit)
    placeholder = "test-" + "credential" * 2
    long_text = "正在核对各项状态。" * 75
    args = {"text": f"  {long_text} 密码：{placeholder}  ", "stage": "start"}
    result = await invoke(ctx, delivery, "commentary.say", args)
    assert result["status"] == "sent"
    snd_id = result["snd_id"]
    request = ctx.store.sends.require(snd_id)
    assert request.id.startswith("snd_ack_cmt_") and SendEngine.is_ack(request)
    assert request.source_refs == batch.event_ids
    content = f"{long_text} 密码：[已隐藏密钥]"
    assert request.content[0].text == content
    await ctx.gate.drain_sends()
    payload, _ = next(iter(adapter_mock.sent.values()))
    assert payload.content[0].text == content
    assert await invoke(ctx, delivery, "commentary.say", args) == result
    assert len(adapter_mock.sent) == 1
    assert placeholder not in str(load(ctx, f"tool_intent:{delivery.id}:commentary.say"))
    assert all(placeholder not in row.model_dump_json() for row in ctx.store.journal.list(trace_id=batch.id))


@pytest.mark.parametrize("worker_cap,cap", [(None, 3), (2, 3), (5, 5)])
async def test_node_valve_interval_and_cap(ctx, active_delivery, worker_cap, cap):
    node, delivery = active_delivery
    assert ctx.config.current.routing.commentary_max_worker_updates == 2
    assert ctx.config.current.routing.commentary_worker_min_interval_s == 60.0
    if worker_cap is not None:
        ctx.config.current.routing.commentary_max_worker_updates = worker_cap
        ctx.store.tasks.put(Task(id="tsk_worker", trace_id=delivery.trace_id, owner_node=node.id,
            title="后台检查", brief="核对状态", status="running", executor=Executor(kind="pi_worker"),
            updated_at=ctx.now()))

    async def say(i):
        return await invoke(ctx, delivery, "commentary.say", {"text": f"已完成第 {i} 项核对"}, call_id=str(i))

    assert (await say(0))["status"] == "sent"
    assert "过短" in (await say(1))["reason"]
    for i in range(2, cap + 1):
        ctx.clock_offset_s += 20
        assert (await say(i))["status"] == "sent"
    ctx.clock_offset_s += 20
    assert "上限" in (await say(cap + 1))["reason"]


@pytest.mark.parametrize("kind,dry_run", [("say", False), ("file", True)])
async def test_owner_outbox_send_starts_worker_cooldown(ctx, active_delivery, kind, dry_run):
    _, delivery = active_delivery
    ctx.config.current.gate.dry_run = dry_run
    trace_id = delivery.trace_id
    result = await invoke(ctx, delivery, "outbox.send", {"kind": kind,
        "target": {"place": delivery.reply_place}, "content": [{"type": "text", "text": "已收到安排"}]})
    assert result["status"] == ("dry_run" if dry_run else "sent")
    state = load(ctx, f"commentary_state:{trace_id}")
    assert state["sent_count"] == state["worker_sent_count"] == state["seq"] == 0
    assert state["last_sent_at"] is not None

    args = dict(trace_id=trace_id, place_key=delivery.reply_place, source="worker", text="已定位异常目录")
    assert "过短" in (await emit_commentary(ctx, **args)).reason
    ctx.clock_offset_s += 60
    assert (await emit_commentary(ctx, **args)).status == "sent"


async def test_place_resolution_and_group_limit(ctx, routed):
    batch, delivery, _ = routed
    assert resolve_commentary_place(ctx, trace_id=batch.id) == batch.place_key
    assert resolve_commentary_place(ctx, trace_id=batch.id, delivery=delivery) == delivery.reply_place
    place = PlaceCard(place_key="sim_qq:commentary-group", title="测试群", kind="group", speak_policy="silent")
    ctx.store.places.put(place)

    async def say(i):
        return await invoke(ctx, delivery, "commentary.say", {"text": "在查了",
            "target_place": place.place_key}, call_id=str(i))

    assert (await say(0))["reason"] == "当前场所不允许中间播报"
    place.speak_policy = "authorized"
    ctx.store.places.put(place)
    # A generic commentary from an unlabelled context passes the separate Gate policy.
    node = ctx.store.nodes.require(delivery.node_id)
    node.base_labels = []
    ctx.store.nodes.put(node)
    assert (await say(1))["status"] == "sent"
    ctx.clock_offset_s += 20
    assert (await say(2))["status"] == "suppressed"


@pytest.mark.parametrize("destination", ["same_channel", "important", "fallback"])
async def test_owner_group_commentary_routes_privately(ctx, monkeypatch, destination):
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    batch = await accept(ctx, text="帮我记录并核对这些事项", account="owner-qq", mention=True)
    batch = await pump(ctx, batch)
    group = ctx.store.places.require(batch.place_key)
    group.speak_policy = "authorized"
    ctx.store.places.put(group)
    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    assert delivery.tags.from_owner and delivery.reply_place == batch.place_key == "sim_qq:project-group"
    delivery.status = "submitted"
    ctx.store.deliveries.put(delivery)
    if destination == "same_channel":
        expected = "sim_qq:owner-direct"
        ctx.store.places.put(PlaceCard(place_key=expected, title="本人私聊", kind="direct",
                                      peer_person_id=ctx.owner().id))
    elif destination == "important":
        expected = "sim_wechat:owner-direct"
    else:
        notify = ctx.config.current.notify
        notify.important.channel_id, notify.important.place_id = batch.place_key.split(":", 1)
        notify.info.place_id = ""
        expected = "sim_tg:owner-direct"

    async def say(call_id, text, **args):
        return await invoke(ctx, delivery, "commentary.say", {"text": text, **args}, call_id=call_id)

    start = await say("start", "已拿到两份名单，正在核对。", stage="start")
    assert start["status"] == "sent"
    first = ctx.store.sends.require(start["snd_id"])
    assert first.target.place == expected and first.content[0].text == "已拿到两份名单，正在核对。"
    ctx.config.current.gate.enforce_label_levels = False
    holding = await say("holding", "在查了", target_place=batch.place_key)
    assert holding["status"] == "sent"
    public = ctx.store.sends.require(holding["snd_id"])
    assert public.target.place == batch.place_key and public.content[0].text == "在查了"
    assert (await say("repeat_holding", "快弄好了", target_place=batch.place_key))["status"] == "suppressed"
    ctx.clock_offset_s += 89
    assert (await say("early", "查到问题了", target_place=batch.place_key))["status"] == "suppressed"
    ctx.clock_offset_s += 1
    mid = await say("mid", "查到名单里有两处同名。", target_place=batch.place_key)
    assert mid["status"] == "sent"
    second = ctx.store.sends.require(mid["snd_id"])
    assert second.target.place == expected and second.content[0].text == "查到名单里有两处同名。"
    ctx.clock_offset_s += 120
    assert (await say("late", "已经快处理好了"))["status"] == "suppressed"


async def test_non_owner_group_commentary_keeps_group_cap(ctx, monkeypatch):
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    group = ctx.store.places.require("sim_qq:project-group")
    group.speak_policy = "authorized"
    ctx.store.places.put(group)
    batch = await accept(ctx, text="GPU 进展怎么样？", mention=True)
    batch = await pump(ctx, batch)
    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    assert not delivery.tags.from_owner and delivery.reply_place == group.place_key
    delivery.status = "submitted"
    ctx.store.deliveries.put(delivery)
    node = ctx.store.nodes.require(delivery.node_id)
    node.base_labels = []
    ctx.store.nodes.put(node)

    statuses = []
    for index, text in enumerate(("正在核对 Vault 和内部主机", "在查了", "快弄好了，稍等一下")):
        result = await invoke(ctx, delivery, "commentary.say", {"text": text}, call_id=str(index))
        statuses.append(result["status"])
        ctx.clock_offset_s += 20
    assert statuses == ["skipped", "sent", "suppressed"]
    send, = ctx.store.sends.list(trace_id=batch.id)
    assert send.target.place == group.place_key and send.content[0].text == "在查了"


async def test_owner_group_commentary_uses_origin_chain_and_batch(ctx, monkeypatch):
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    batch = await accept(ctx, text="帮我记一下", account="owner-wx", channel="sim_wechat", mention=True)
    batch = await pump(ctx, batch)
    original, = ctx.store.deliveries.list(trace_id=batch.id)
    handoff = original.model_copy(update={"id": new_id("dlv"), "origin_dlv_id": original.id, "tags": None})
    assert resolve_commentary_place(ctx, trace_id=batch.id) == "sim_wechat:owner-direct"

    batch.tags.from_owner = False
    ctx.store.batches.put(batch)
    assert resolve_commentary_place(ctx, trace_id=batch.id, delivery=handoff) == "sim_wechat:owner-direct"

    original.tags.from_owner = False
    original.origin_dlv_id = handoff.id
    ctx.store.deliveries.put(original)
    ctx.store.deliveries.put(handoff)
    assert resolve_commentary_place(ctx, trace_id=batch.id, delivery=handoff) == batch.place_key


@pytest.mark.parametrize("missing_owner", ["missing_record", "none"])
def test_owner_private_place_falls_back_to_console_without_owner(ctx, monkeypatch, missing_owner):
    def owner():
        if missing_owner == "missing_record":
            raise StopIteration
        return None

    monkeypatch.setattr(ctx, "owner", owner)
    assert owner_private_place(ctx, source_place="sim_qq:project-group") == "console:owner"


@pytest.mark.parametrize("status", ["failed", "blocked", "unknown", "exception"])
async def test_commentary_failure_is_best_effort_and_fire_once(ctx, active_delivery, monkeypatch, status):
    _, delivery = active_delivery

    async def send(request):
        if status == "exception":
            raise RuntimeError("模拟发送失败")
        return request.model_copy(update={"status": status})

    submit = AsyncMock(side_effect=send)
    monkeypatch.setattr(ctx.gate, "submit", submit)
    args = {"trace_id": delivery.trace_id, "place_key": delivery.reply_place, "text": "正在核对状态",
            "dedup_seed": "one-attempt"}
    first = await emit_commentary(ctx, **args)
    second = await emit_commentary(ctx, **args)
    assert first.status == second.status == "skipped" and first.snd_id == second.snd_id
    assert submit.await_count == 1
    row, = ctx.store.journal.list(trace_id=delivery.trace_id, module="B4", action="send")
    assert row.outcome == "failed"


async def test_concurrent_commentary_respects_one_message_cap(ctx, active_delivery, monkeypatch):
    _, delivery = active_delivery
    ctx.config.current.routing.commentary_max_per_delivery = 1
    original_submit = ctx.gate.submit
    entered, release = asyncio.Event(), asyncio.Event()

    async def submit(request):
        entered.set()
        await release.wait()
        return await original_submit(request)

    monkeypatch.setattr(ctx.gate, "submit", submit)
    first = asyncio.create_task(invoke(ctx, delivery, "commentary.say", {"text": "正在核对"}, call_id="first"))
    await asyncio.wait_for(entered.wait(), timeout=1)
    second = asyncio.create_task(invoke(ctx, delivery, "commentary.say", {"text": "找到记录"}, call_id="second"))
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(first, second)
    assert [result["status"] for result in results] == ["sent", "suppressed"]


@pytest.mark.parametrize("trigger", ["duplicate_start", "after_owner_reply"])
async def test_duplicate_start_commentary_is_suppressed(ctx, routed, trigger):
    batch, delivery, _ = routed
    if trigger == "duplicate_start":
        first = await invoke(ctx, delivery, "commentary.say", {"text": "正在核对任务", "stage": "start"}, call_id="s1")
        assert first["status"] == "sent"
    else:
        reply = await invoke(ctx, delivery, "outbox.send", {
            "kind": "say", "target": {"place": delivery.reply_place},
            "content": [{"type": "text", "text": "已转后台处理"}],
        }, call_id="r1")
        assert reply["status"] == "sent"
    dup = await invoke(ctx, delivery, "commentary.say", {"text": "我再起头说一遍", "stage": "start"}, call_id="s2")
    assert dup["status"] == "suppressed" and "重复" in dup["reason"]


async def test_third_party_outbox_send_does_not_cancel_owner_delayed_ack(ctx, routed):
    batch, delivery, timer = routed
    third_party = PlaceCard(place_key="sim_wechat:colleague-direct", title="同事私聊", kind="direct")
    ctx.store.places.put(third_party)
    node = ctx.store.nodes.require(delivery.node_id)
    node.base_labels = []
    ctx.store.nodes.put(node)

    res = await invoke(ctx, delivery, "outbox.send", {
        "kind": "say", "target": {"place": third_party.place_key},
        "content": [{"type": "text", "text": "先跟同事同步一下"}],
    }, call_id="colleague")
    assert res["status"] == "sent"
    assert not timer.cancelled()
    await asyncio.wait_for(timer, timeout=1)
    ack = ctx.store.sends.require(f"snd_ack_{batch.id}")
    assert ack.status == "sent" and ack.target.place == batch.place_key


@pytest.mark.parametrize(("text", "judge_available", "expected_ack"), [
    ("GPU 进展怎么样？", True, True),
    ("你好", True, False),
    ("查下我的仓库", False, True),
])
async def test_delayed_ack_covers_questions_and_unjudged_but_skips_chat(
    ctx, monkeypatch, text, judge_available, expected_ack,
):
    ctx.config.current.routing.quick_ack_text = "我来处理。"
    ctx.config.current.routing.quick_ack_delay_s = .05
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    ctx.judge.set_available(judge_available)
    if text == "你好":
        # Make chat confidence >= quick_ack_threshold so high-confidence chat skips delayed ack.
        ctx.judge.set_available(True)
    batch = await accept(ctx, text=text, channel="sim_wechat", account="owner-wx",
                         place="owner-direct", kind="direct")
    if text == "你好":
        orig = ctx.judge.judge_many
        async def high_conf_chat(ids, inputs):
            res = await orig(ids, inputs)
            if "matter" in res:
                res["matter"] = res["matter"].model_copy(update={"choice": "chat", "confidence": 0.95})
            return res
        monkeypatch.setattr(ctx.judge, "judge_many", high_conf_chat)
    try:
        batch = await pump(ctx, batch)
        timer = getattr(ctx, "_delayed_ack_tasks", {}).get(batch.id)
        if expected_ack:
            assert timer is not None
            await asyncio.wait_for(timer, timeout=1)
            ack = ctx.store.sends.require(f"snd_ack_{batch.id}")
            assert ack.status == "sent"
        else:
            assert timer is None
            assert ctx.store.sends.get(f"snd_ack_{batch.id}") is None
    finally:
        await stop_delayed_acks(ctx)


async def test_external_direct_reply_allows_single_short_commentary_and_respects_silent(ctx, monkeypatch):
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())
    peer = PlaceCard(place_key="sim_wechat:peer-direct", title="协作者甲", kind="direct", speak_policy=None)
    ctx.store.places.put(peer)
    batch = await accept(ctx, text="帮我看下服务器号是不是过期了", channel="sim_wechat",
                         account="peer-wx", place="peer-direct", kind="direct")
    batch = await pump(ctx, batch)
    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    assert delivery.expect == "reply" and delivery.reply_place == peer.place_key
    delivery.status = "submitted"
    ctx.store.deliveries.put(delivery)
    node = ctx.store.nodes.require(delivery.node_id)
    node.base_labels = []
    ctx.store.nodes.put(node)

    first = await invoke(ctx, delivery, "commentary.say", {"text": "我去查一下，稍等", "stage": "start"}, call_id="c1")
    assert first["status"] == "sent"
    sent = ctx.store.sends.require(first["snd_id"])
    assert sent.target.place == peer.place_key and sent.content[0].text == "我去查一下，稍等"

    ctx.clock_offset_s += 30
    second = await invoke(ctx, delivery, "commentary.say", {"text": "正在排查日志"}, call_id="c2")
    assert second["status"] == "suppressed"

    other_peer = PlaceCard(place_key="sim_wechat:other-peer", title="其他私聊", kind="direct", speak_policy=None)
    ctx.store.places.put(other_peer)
    wrong_place = await invoke(ctx, delivery, "commentary.say",
                               {"text": "我去查一下", "target_place": other_peer.place_key}, call_id="c3")
    assert wrong_place["status"] == "skipped" and wrong_place["reason"] == "当前场所不允许中间播报"

    peer.speak_policy = "silent"
    ctx.store.places.put(peer)
    silent_res = await invoke(ctx, delivery, "commentary.say", {"text": "我去查一下"}, call_id="c4")
    assert silent_res["status"] == "skipped" and silent_res["reason"] == "当前场所不允许中间播报"
