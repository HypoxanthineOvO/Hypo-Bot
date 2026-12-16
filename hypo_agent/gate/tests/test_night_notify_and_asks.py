from datetime import datetime, timedelta
import json
from zoneinfo import ZoneInfo

import httpx
import pytest

from hypo_agent.gate import Gate
from hypo_agent.gate.night_mode import evaluate_night_autonomous
from hypo_agent.gate.notify import (
    L2_PENDING_PREFIX, NIGHT_NOTIFY_PREFIX, NIGHT_ROUTE_PREFIX, OPS_ALERT_PREFIX, owner_is_sleeping,
)
from hypo_agent.gate.tests.test_notify_voice_bypass import voice_bridge
from hypo_agent.outbound import Outbound
from hypo_agent.schema import (
    AskChange, AskContext, AskOwnerArgs, CapCall, Event, GateVerdict, Label, OwnerTarget, Place, PlaceTarget,
    SendContent, Sender, SendRequest, TaskBlock, ToolInvocation, new_id,
)


INFO_ROUTE = "sim_tg:owner-direct"
IMPORTANT_ROUTE = "sim_wechat:owner-direct"


@pytest.fixture
def clock(ctx, monkeypatch):
    at = datetime(2026, 12, 4, 1, tzinfo=ZoneInfo("Asia/Shanghai"))
    ctx.config.current.gate.night_autonomous.enabled = True
    monkeypatch.setattr(ctx, "now", lambda: at)

    def set_time(hour, minute=0):
        nonlocal at
        at = at.replace(hour=hour, minute=minute)

    return set_time


@pytest.fixture
def owner_delivery(ctx, active_delivery):
    node, delivery = active_delivery
    at = ctx.now()
    delivery.events = [Event(id=new_id("evt"), kind="message", dedup_key="console:owner-night-tests",
        channel_id="console", place=Place(id="owner", kind="direct", title="控制台"),
        sender=Sender(account="console-owner", display_name="本人"), bat_id=delivery.trace_id,
        occurred_at=at, received_at=at)]
    ctx.store.deliveries.put(delivery)
    return node, delivery


def ask_args(question="这份文稿可以继续修改吗？", *, guess="", urgency="now"):
    return AskOwnerArgs(question=question, options=["同意", "拒绝"], urgency=urgency,
                        context=AskContext(who="", where="", quote="", guess=guess))


async def notify_from_node(ctx, owner_delivery, *, call_id="notify", topic=None, text="请看一眼进展"):
    node, delivery = owner_delivery
    return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id=call_id,
        name="outbox.send", arguments={"kind": "notify_owner", "target": {"owner_tier": "important", "topic": topic},
                                       "content": [{"type": "text", "text": text}]}))
    await ctx.gate.drain_voice_announcements()


@pytest.mark.parametrize("text, route", [
    ("生产服务中断，收到安全告警", IMPORTANT_ROUTE),
    ("收到密钥轮换失败告警", IMPORTANT_ROUTE),
    ("请看一眼进展", INFO_ROUTE),
])
async def test_important_node_notice_preserves_urgent_route(ctx, clock, owner_delivery, text, route):
    result = await notify_from_node(ctx, owner_delivery, text=text)
    await ctx.gate.drain_voice_announcements()
    assert ctx.store.get_send_route(result["snd_id"]) == route


def notice_for(ctx, ask_id):
    return ctx.store.sends.require("snd_notice_" + ask_id)


async def test_night_ask_tool_uses_info_and_keeps_ask_open(ctx, clock, owner_delivery, voice_bridge, adapter_mock):
    _, voice_calls = voice_bridge
    ctx.config.current.notify.voice_bypass.tiers = ["important", "info"]
    node, delivery = owner_delivery
    result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="ask",
        name="ask.owner", arguments=ask_args().model_dump()))
    await ctx.gate.drain_voice_announcements()
    ask = ctx.store.asks.require(result["ask_id"])
    notice = notice_for(ctx, ask.id)
    assert ask.status == "open" and ask.urgency == "now"
    assert ctx.gate.resolve_ask_id(f"#{ask.code}") == ask.id
    assert notice.status == "sent" and notice.target.owner_tier == "info"
    assert ctx.store.get_send_route(notice.id) == INFO_ROUTE
    ((_, _, path, _), (message, _)), = adapter_mock.sent.items()
    assert path == "/sim_tg" and f"#{ask.code}" in message.content[0].text
    assert voice_calls == []
    entry = next(e for e in ctx.store.journal.list(trace_id=delivery.trace_id) if e.summary == "请示通知")
    assert entry.detail["night_downgraded"] is True and entry.detail["original_tier"] == "important"


@pytest.mark.parametrize("proposal", [
    {"action_kind": "delete_data"}, {"action_kind": "auth_secret_change"},
    {"action_kind": "spend_money"}, {"action_kind": "external_secret_transfer"},
    {"action_kind": "vault_access"}, {"action_kind": "core_code_deploy"},
    {"action_kind": "data_write", "hard_redline_risk": "delete_data"},
])
async def test_hard_redline_ask_uses_important_even_after_quiet_notice(ctx, clock, voice_bridge, proposal):
    trace_id = new_id("bat")
    quiet = await ctx.gate.ask(trace_id, "core", ask_args())
    assert ctx.store.get_send_route(notice_for(ctx, quiet.id).id) == INFO_ROUTE
    ask_id, task_id = new_id("ask"), new_id("tsk")
    ctx.gate.meta_put("worker:proposal:" + task_id, {"ask_id": ask_id, **proposal})
    ask = await ctx.gate.new_ask(trace_id, "core", ask_args(), TaskBlock(tsk_id=task_id), ask_id=ask_id)

    notice = notice_for(ctx, ask.id)
    assert notice.status == "sent" and notice.target.owner_tier == "important"
    assert ctx.store.get_send_route(notice.id) == IMPORTANT_ROUTE
    assert voice_bridge[1] == []


async def test_external_secret_block_keeps_important_notice(ctx, clock):
    # Exercise the stored verdict and SendBlock used by a real send approval.
    request = SendRequest(id=new_id("snd"), trace_id="system", from_node="core", kind="say",
        target=PlaceTarget(place="sim_wechat:test-peer"), content_hash="synthetic-secret-block",
        content=[SendContent(type="text", text="[测试用占位符]")],
        verdict=GateVerdict(decision="ask_owner", reason="对外内容检测到疑似私密凭据"))
    ctx.store.sends.put(request)
    ask = await ctx.gate.ask_for_send(request)

    notice = notice_for(ctx, ask.id)
    assert ctx.store.sends.require(request.id).status == "waiting_ask"
    assert notice.target.owner_tier == "important"
    assert ctx.store.get_send_route(notice.id) == IMPORTANT_ROUTE


@pytest.mark.parametrize(("question", "guess"), [
    ("收到紧急安全告警，要执行隔离吗？", ""), ("需要现在处理吗？", "系统宕机，入口不可用。"),
])
async def test_explicit_incident_text_keeps_important_notice(ctx, clock, question, guess):
    ask = await ctx.gate.ask("system", "core", ask_args(question, guess=guess))
    assert notice_for(ctx, ask.id).target.owner_tier == "important"


@pytest.mark.parametrize(("question", "guess", "subject"), [
    ("可以支付这笔订单吗？", "", None),
    ("可以执行这项操作吗？", "删除历史数据", None),
    ("要应用这项变更吗？", "", "生产环境部署核心服务"),
    ("可以读取密码库吗？", "", None),
    ("可以改密码吗？", "", None),
    ("可以轮换token吗？", "", None),
    ("可以将私钥发给供应商吗？", "", None),
])
async def test_direct_redline_ask_tool_uses_important(ctx, clock, owner_delivery, question, guess, subject):
    node, delivery = owner_delivery
    args = ask_args(question, guess=guess)
    if subject:
        args.change = AskChange(subject=subject, before="当前状态", after="变更方案")
    result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="redline-ask",
        name="ask.owner", arguments=args.model_dump()))
    await ctx.gate.drain_voice_announcements()

    notice = notice_for(ctx, result["ask_id"])
    assert notice.status == "sent" and ctx.store.get_send_route(notice.id) == IMPORTANT_ROUTE


@pytest.mark.parametrize(("effect", "labels", "route"), [
    ("write", [Label(info_class="money")], IMPORTANT_ROUTE),
    ("act", [], IMPORTANT_ROUTE),
    ("write", [Label(info_class="schedule")], INFO_ROUTE),
])
async def test_capability_approval_night_route(ctx, clock, owner_delivery, effect, labels, route):
    node, delivery = owner_delivery
    cap = ctx.capability.capability("booking.lessons.create")
    cap.gate, cap.effect, cap.labels = "ask", effect, labels
    call = CapCall(id=new_id("cap"), trace_id=delivery.trace_id, dlv_id=delivery.id,
                   from_node=node.id, capability_id=cap.id, args={}, status="received")
    result = await ctx.gate.check_capability(call, cap)

    assert result.status == "waiting_ask"
    ask = ctx.gate.blocking_ask("cap_id", call.id)
    notice = notice_for(ctx, ask.id)
    assert notice.status == "sent" and ctx.store.get_send_route(notice.id) == route


@pytest.mark.parametrize(("topic", "expected_topic"), [(None, "quiet"), ("项目进展", "projects")])
async def test_night_node_notify_uses_info_route_and_topic(ctx, clock, owner_delivery, voice_bridge, adapter_mock,
                                                        monkeypatch, topic, expected_topic):
    cfg = ctx.config.current.notify
    cfg.info.topics["夜间留档"] = "quiet"

    def handle(request):
        response = adapter_mock.handle(request)
        if request.url.path == "/sim_tg/v1/capabilities":
            return httpx.Response(200, json={**response.json(), "supports_topics": True})
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(ctx, "http", client)
        result = await notify_from_node(ctx, owner_delivery, topic=topic)
        await ctx.gate.drain_voice_announcements()
        clock(12)
        assert await notify_from_node(ctx, owner_delivery, topic=topic) == result
        await ctx.gate.drain_voice_announcements()
        duplicate = await notify_from_node(ctx, owner_delivery, call_id="new-call", topic=topic)
        await ctx.gate.drain_voice_announcements()
        assert duplicate == result

    assert result["status"] == "sent" and ctx.store.get_send_route(result["snd_id"]) == INFO_ROUTE
    request = ctx.store.sends.require(result["snd_id"])
    assert request.target == OwnerTarget(owner_tier="important", topic=topic)
    assert ctx.gate.meta_get(NIGHT_ROUTE_PREFIX + request.id) == {
        "owner_tier": "info", "topic": topic or "夜间留档", "silent_only": True}
    replay = request.model_copy(update={"status": "received", "verdict": None})
    assert await ctx.gate.submit(replay) == request
    await ctx.gate.drain_voice_announcements()
    ((_, _, path, _), (message, _)), = adapter_mock.sent.items()
    assert path == "/sim_tg" and message.topic == expected_topic and message.disable_notification is None
    assert len(adapter_mock.sent) == 1 and voice_bridge[1] == []
    entry = next(e for e in ctx.store.journal.list() if e.summary == "夜间自主模式：非紧急重要提醒已静默降级为 info")
    assert entry.detail["target"] == {"owner_tier": "info", "topic": topic or "夜间留档"}


async def test_quiet_routes_never_fall_back_to_important(ctx, clock, owner_delivery, adapter_mock, monkeypatch):
    cfg = ctx.config.current.notify
    cfg.fallbacks = [cfg.important]

    def handle(request):
        if request.method == "POST" and request.url.path == "/sim_tg/v1/send":
            return adapter_mock.error(403, "forbidden", "静默路由不可用")
        return adapter_mock.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(ctx, "http", client)
        node_notice = await notify_from_node(ctx, owner_delivery)
        await ctx.gate.drain_voice_announcements()
        ask = await ctx.gate.ask("system", "core", ask_args())
        worker_notice = await ctx.gate.notify_owner("info", "夜间已代为执行", topic="夜间自主")
        await ctx.gate.drain_voice_announcements()

    assert node_notice["status"] == notice_for(ctx, ask.id).status == worker_notice.status == "failed"
    assert ctx.store.asks.require(ask.id).status == "open"
    assert adapter_mock.sent == {}


def approved_node_notice(ctx, owner_delivery):
    node, delivery = owner_delivery
    request = SendRequest(id=new_id("snd"), trace_id=delivery.trace_id, dlv_id=delivery.id, from_node=node.id,
        kind="notify_owner", target=OwnerTarget(owner_tier="important"),
        content=[SendContent(type="text", text="恢复后的进展")], content_hash="recovery-note",
        status="approved", verdict=GateVerdict(decision="allow", reason="发给本人"))
    return ctx.store.sends.put(request)


@pytest.mark.parametrize("route_chosen_before_restart", [False, True])
async def test_recovery_applies_or_reuses_night_route(ctx, clock, owner_delivery, adapter_mock,
                                                       route_chosen_before_restart):
    clock(23, 29)
    request = approved_node_notice(ctx, owner_delivery)
    key = NIGHT_ROUTE_PREFIX + request.id
    assert ctx.gate.meta_get(key) is None and ctx.store.get_send_route(request.id) is None
    clock(23, 31)
    if route_chosen_before_restart:
        assert ctx.gate.resolve_target(request) == [INFO_ROUTE]
        assert ctx.gate.meta_get(key)["silent_only"] is True
        clock(12)
    ctx.gate, ctx.outbound = Gate(ctx), Outbound(ctx)
    await ctx.outbound.reconcile()

    sent = ctx.store.sends.require(request.id)
    assert sent.status == "sent" and sent.target == request.target and sent.attempts == 1
    assert ctx.gate.meta_get(key)["silent_only"] is True
    assert ctx.store.get_send_route(sent.id) == INFO_ROUTE
    assert [req.url.path for req in adapter_mock.requests if req.method == "POST"] == ["/sim_tg/v1/send"]


async def test_unknown_important_notice_recovers_original_route(ctx, clock, owner_delivery, adapter_mock):
    clock(23, 29)
    request = approved_node_notice(ctx, owner_delivery)
    ctx.outbound.intent(request, IMPORTANT_ROUTE)
    request.status = "unknown"
    ctx.store.sends.put(request)

    clock(23, 31)
    ctx.gate, ctx.outbound = Gate(ctx), Outbound(ctx)
    await ctx.outbound.reconcile()

    assert ctx.store.sends.require(request.id).status == "sent"
    assert ctx.store.get_send_route(request.id) == IMPORTANT_ROUTE
    assert ctx.gate.meta_get(NIGHT_ROUTE_PREFIX + request.id) is None
    assert any(req.method == "GET" and req.url.path == f"/sim_wechat/v1/send/{request.id}"
               for req in adapter_mock.requests)
    ((_, _, _, _), (message, _)), = adapter_mock.sent.items()
    assert message.disable_notification is False


async def test_unknown_night_notice_replays_same_silent_payload(ctx, clock, owner_delivery, adapter_mock,
                                                        monkeypatch):
    request = approved_node_notice(ctx, owner_delivery)
    cfg = ctx.config.current.notify
    cfg.info.topics["夜间留档"] = "quiet"
    recovering = False
    payloads = []

    def handle(req):
        if req.url.path == "/sim_tg/v1/capabilities":
            return httpx.Response(200, json={**adapter_mock.handle(req).json(), "supports_topics": True})
        if req.method == "POST":
            payloads.append((req.url.path, json.loads(req.content)))
        if not recovering and req.url.path.startswith("/sim_tg/v1/send"):
            raise httpx.ReadTimeout("发送回执暂不可用", request=req)
        return adapter_mock.handle(req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(ctx, "http", client)
        assert (await ctx.outbound.send(request)).status == "unknown"
        clock(12)
        cfg.info.topics["夜间留档"] = "changed"
        recovering = True
        ctx.gate, ctx.outbound = Gate(ctx), Outbound(ctx)
        await ctx.outbound.reconcile()

    stored = ctx.store.sends.require(request.id)
    assert stored.status == "sent" and stored.target == request.target
    assert len(payloads) == 2 and payloads[0] == payloads[1]
    path, payload = payloads[1]
    assert path == "/sim_tg/v1/send" and payload["topic"] == "quiet"
    assert "disable_notification" not in payload


async def test_legacy_night_target_dedup(ctx, clock, owner_delivery):
    request = approved_node_notice(ctx, owner_delivery)
    legacy = request.model_copy(update={"target": OwnerTarget(owner_tier="info", topic="夜间留档"), "status": "sent"})
    ctx.store.sends.put(legacy)
    ctx.gate.meta_put(NIGHT_NOTIFY_PREFIX + request.id, True)

    clock(12)
    assert await ctx.gate.submit(request) == legacy
    await ctx.gate.drain_voice_announcements()
    assert await ctx.gate.submit(request.model_copy(update={"id": new_id("snd")})) == legacy
    await ctx.gate.drain_voice_announcements()


async def test_failed_important_ask_retry_uses_quiet_route_after_window_starts(ctx, clock, adapter_mock, monkeypatch):
    clock(23, 29)
    available = False

    def handle(request):
        if not available and request.method == "POST":
            return adapter_mock.error(403, "forbidden", "入夜前投递失败")
        return adapter_mock.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(ctx, "http", client)
        ask = await ctx.gate.ask("system", "core", ask_args())
        notice = notice_for(ctx, ask.id)
        assert notice.target.owner_tier == "important" and notice.status == "failed"

        available = True
        clock(23, 35)
        await ctx.gate.retry_notices()

    notice = notice_for(ctx, ask.id)
    assert notice.target.owner_tier == "info" and notice.status == "sent"
    assert ctx.store.get_send_route(notice.id) == INFO_ROUTE
    assert ctx.store.asks.require(ask.id).status == "open"


@pytest.mark.parametrize("recent_activity", [False, True])
async def test_night_ops_text_and_node_alarm_keep_important_routes(ctx, clock, owner_delivery, voice_bridge,
                                                                   recent_activity):
    presence, calls = voice_bridge
    assert not owner_is_sleeping(ctx, ctx.now())
    if recent_activity:
        archive_owner_activity(ctx, ctx.now() - timedelta(minutes=1))
        assert evaluate_night_autonomous(ctx)["reason"] == "owner_active"
    ops = await ctx.gate.submit(ctx.gate.owner_request("important", "系统告警", request_id=OPS_ALERT_PREFIX + "night"))
    await ctx.gate.drain_voice_announcements()
    assert ops.target.owner_tier == "important" and ctx.store.get_send_route(ops.id) == IMPORTANT_ROUTE
    assert calls == []

    presence["sleeping"] = True
    ctx.config.current.notify.voice_bypass.alarm_topics.append("自定义叫醒")
    alarm = await notify_from_node(ctx, owner_delivery, topic="自定义叫醒")
    await ctx.gate.drain_voice_announcements()
    assert ctx.store.get_send_route(alarm["snd_id"]) == IMPORTANT_ROUTE
    assert [call.url.path for call in calls] == ["/presence", "/voice/announce"]
    payload = json.loads(calls[-1].content)
    assert (payload["request_id"], payload["mode"], payload["bypass_sleep"]) == (alarm["snd_id"], "alarm", True)


def archive_owner_activity(ctx, at):
    event_id = new_id("evt")
    ctx.store.events.put(Event(id=event_id, kind="message", dedup_key=event_id, bat_id=new_id("bat"),
        channel_id="sim_wechat_owner", seen_from="owner", from_self=True, occurred_at=at, received_at=at))


async def test_buffered_non_alarm_voice_waits_through_night_window(ctx, clock, voice_bridge):
    _, calls = voice_bridge
    ctx.config.current.notify.voice_bypass.l2_buffer_s = 600
    clock(7, 49)
    # Queue it before enabling the night window, then let the duty tick find it due.
    ctx.config.current.gate.night_autonomous.enabled = False
    archive_owner_activity(ctx, ctx.now() - timedelta(minutes=1))
    request = await ctx.gate.notify_owner("important", "稍后处理")
    await ctx.gate.drain_voice_announcements()
    key = L2_PENDING_PREFIX + request.id
    assert ctx.gate.meta_get(key)
    ctx.config.current.gate.night_autonomous.enabled = True
    clock(7, 59)
    assert evaluate_night_autonomous(ctx)["reason"] == "owner_active"
    await ctx.gate.flush_pending_voice_nudges()
    assert calls == [] and ctx.gate.meta_get(key)
    clock(8)
    await ctx.gate.flush_pending_voice_nudges()
    assert [call.url.path for call in calls] == ["/presence", "/voice/announce"]
    assert ctx.gate.meta_get(key) is None


@pytest.mark.parametrize(("hour", "enabled", "suppress", "spoken"), [
    (12, True, True, True), (1, False, True, True), (1, True, False, False),
])
async def test_only_active_night_policy_downgrades_routes(ctx, clock, owner_delivery, voice_bridge,
                                                        hour, enabled, suppress, spoken):
    _, voice_calls = voice_bridge
    clock(hour)
    cfg = ctx.config.current.gate.night_autonomous
    cfg.enabled, cfg.suppress_non_urgent_owner_interrupts = enabled, suppress
    ask = await ctx.gate.ask("system", "core", ask_args())
    notice = notice_for(ctx, ask.id)
    node_notice = await notify_from_node(ctx, owner_delivery)
    await ctx.gate.drain_voice_announcements()
    assert ask.status == "open" and notice.target.owner_tier == "important"
    assert ctx.store.get_send_route(notice.id) == ctx.store.get_send_route(node_notice["snd_id"]) == IMPORTANT_ROUTE
    calls = [call.url.path for call in voice_calls]
    assert calls == (["/presence", "/voice/announce"] * 2 if spoken else [])


async def test_nightly_ask_still_defers_to_digest(ctx, clock, voice_bridge, adapter_mock):
    ask = await ctx.gate.ask("system", "core", ask_args(urgency="nightly"))
    notice = notice_for(ctx, ask.id)
    assert ask.status == "open" and notice.status == "deferred" and notice.target.owner_tier == "nightly"
    assert ctx.store.digest.get(notice.id) and not adapter_mock.sent and not voice_bridge[1]


async def test_standalone_ask_with_redline_change_after_stays_important_at_night(ctx, clock, adapter_mock):
    ask = await ctx.gate.ask("system", "core", AskOwnerArgs(
        question="同意处理这张订单吗？",
        options=["同意", "拒绝"],
        urgency="now",
        context=AskContext(who="", where="", quote="", guess=""),
        change=AskChange(subject="订单处理", before="待处理", after="支付这笔订单 500 元"),
    ))
    notice = notice_for(ctx, ask.id)
    assert ask.status == "open" and notice.target.owner_tier == "important"
    assert ctx.store.get_send_route(notice.id) == IMPORTANT_ROUTE


async def test_recovered_unattempted_normal_ask_notice_downgrades_at_night(ctx, clock, adapter_mock):
    clock(23, 29)
    ask = await ctx.gate.ask("system", "core", ask_args(question="要把课件改成英文吗？"), notify=False)
    request = ctx.gate.owner_request("important", ctx.gate.ask_text(ask), topic="请示",
                                     trace_id=ask.trace_id, request_id="snd_notice_" + ask.id)
    request.status = "approved"
    ctx.store.sends.put(request)
    clock(23, 31)
    result = await ctx.outbound.send(request)
    assert result.status == "sent"
    assert ctx.store.get_send_route(result.id) == INFO_ROUTE
    assert any(path == "/sim_tg" and sid == result.id for _, _, path, sid in adapter_mock.sent)


async def test_recovered_quiet_ask_does_not_pin_subsequent_payment_ask_in_same_trace(ctx, clock, adapter_mock):
    trace_id = "bat_same_trace_payment"
    clock(23, 29)
    normal_ask = await ctx.gate.ask(trace_id, "core", ask_args(question="要把课件改成英文吗？"), notify=False)
    normal_req = ctx.gate.owner_request("important", ctx.gate.ask_text(normal_ask), topic="请示",
                                        trace_id=trace_id, request_id="snd_notice_" + normal_ask.id)
    normal_req.status = "approved"
    ctx.store.sends.put(normal_req)
    clock(23, 31)
    first = await ctx.outbound.send(normal_req)
    assert first.status == "sent" and ctx.store.get_send_route(first.id) == INFO_ROUTE

    payment_ask = await ctx.gate.ask(trace_id, "core", AskOwnerArgs(
        question="同意支付这笔 500 元费用吗？", options=["同意", "拒绝"], urgency="now",
        context=AskContext(who="", where="", quote="", guess=""),
    ))
    payment_notice = notice_for(ctx, payment_ask.id)
    assert ctx.store.get_send_route(payment_notice.id) == IMPORTANT_ROUTE
    assert any(path == "/sim_wechat" and sid == payment_notice.id for _, _, path, sid in adapter_mock.sent)
