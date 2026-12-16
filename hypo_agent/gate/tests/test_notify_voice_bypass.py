from datetime import timedelta
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from hypo_agent.config.models import VoiceBypassConfig
from hypo_agent.gate.notify import BLOCK_NOTICE_PREFIX, L2_PENDING_PREFIX, OPS_ALERT_PREFIX, OPS_CONSOLE_ALERT_PREFIX
from hypo_agent.schema import Delivery, DeliveryPerson, Event, FileRef, Place, PlaceTarget, SendContent, Sender, ToolInvocation, new_id


@pytest.fixture
def voice_bridge(ctx, monkeypatch):
    ctx.config.current.notify.voice_bypass = VoiceBypassConfig(
        enabled=True, endpoint="http://127.0.0.1:19001", timeout_s=1.5, l2_buffer_s=0,
    )
    presence = {"ha_ready": True, "at_home": True, "sleeping": False}
    calls = []

    def handle(request):
        calls.append(request)
        if request.url.path == "/presence":
            return httpx.Response(200, json=presence)
        assert request.url.path == "/voice/announce"
        payload = json.loads(request.content)
        assert ctx.store.sends.require(payload["request_id"]).status == "sent"
        return httpx.Response(200, json={"spoken": True})

    monkeypatch.setattr(ctx.gate, "_voice_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(handle), trust_env=False))
    return presence, calls


async def test_voice_runs_after_send_and_speaks_the_notification_facts(ctx, voice_bridge, adapter_mock):
    _, calls = voice_bridge
    cfg = ctx.config.current.notify.voice_bypass
    cfg.speaker_entity = "media_player.bedroom"
    ctx.store.files.put(FileRef(id="fil_voice_attachment", path="report.txt", name="report.txt",
                                mime="text/plain", size=1, origin="test"))
    body = "## **张老师的项目**\n[私人报告](https://example.test/a(b)) https://example.test/skip\n"
    request = ctx.gate.owner_request("important", body, topic="张老师的私事")
    request.content.extend([
        SendContent(type="file", file_id="fil_voice_attachment"),
        SendContent(type="text", text="`已更新` *请读* " + "甲" * 40),
    ])

    result = await ctx.gate.dispatch(request)
    await ctx.gate.drain_voice_announcements()
    assert result.status == "sent"
    assert await ctx.gate.dispatch(request) == result
    await ctx.gate.drain_voice_announcements()
    assert [(req.method, str(req.url)) for req in calls] == [
        ("GET", "http://127.0.0.1:19001/presence"),
        ("POST", "http://127.0.0.1:19001/voice/announce"),
    ]
    assert all(req.extensions["timeout"]["read"] == 1.5 for req in calls)
    assert json.loads(calls[1].content) == {
        "request_id": request.id, "text": "提醒一下，张老师的项目。私人报告。附件 report.txt。已更新 请读 " + "甲" * 40 + "。",
        "mode": "normal", "bypass_sleep": False, "speaker_entity": "media_player.bedroom",
    }
    assert "http" not in json.loads(calls[1].content)["text"]
    (sent, _), = adapter_mock.sent.values()
    assert sent.content[0].text == body


async def test_voice_shortens_for_configured_budget(ctx, voice_bridge):
    _, calls = voice_bridge
    ctx.config.current.notify.voice_bypass.max_chars = 20
    await ctx.gate.notify_owner("important", "王老师问你周五下午能否参加开题讨论，地点信息楼一楼")
    await ctx.gate.drain_voice_announcements()
    assert json.loads(calls[-1].content)["text"] == "提醒一下，王老师问你周五下午能否参加开…"


async def test_ops_voice_speaks_the_alert_and_its_next_step(ctx, voice_bridge):
    _, calls = voice_bridge
    text = "gpu1 连不上了\n已失联约 12 分钟\n建议：检查电源和网络\n主机监控 · 12-08 10:00"
    await ctx.gate.submit(ctx.gate.owner_request("important", text, request_id=OPS_ALERT_PREFIX + "test"))
    await ctx.gate.drain_voice_announcements()
    assert json.loads(calls[-1].content)["text"] == "系统告警：主机监控，gpu1 连不上了。检查电源和网络。"


@pytest.mark.parametrize(("ha_ready", "at_home", "sleeping", "alarm", "spoken"), [
    (False, True, False, False, False),
    (True, False, False, False, False),
    (True, None, False, False, False),
    (True, True, True, False, False),
    (True, True, None, False, False),
    (False, None, True, True, False),
    (True, False, True, True, False),
    (True, True, True, True, True),
    (True, None, True, True, True),
])
async def test_voice_presence_gate(ctx, voice_bridge, ha_ready, at_home, sleeping, alarm, spoken):
    presence, calls = voice_bridge
    presence.update(ha_ready=ha_ready, at_home=at_home, sleeping=sleeping)
    result = await ctx.gate.notify_owner("info" if alarm else "important", "到了约好的起床时间，九点要开组会",
                                         topic="叫醒" if alarm else None)
    await ctx.gate.drain_voice_announcements()
    assert result.status == "sent"
    assert [req.method for req in calls] == (["GET", "POST"] if spoken else ["GET"])
    if spoken:
        assert json.loads(calls[-1].content) == {
            "request_id": result.id, "text": "起床啦，到了约好的起床时间，九点要开组会。", "mode": "alarm",
            "bypass_sleep": True,
        }


async def test_alarm_request_prefix_bypasses_tier_and_sleep(ctx, voice_bridge):
    presence, calls = voice_bridge
    ctx.config.current.notify.voice_bypass.l2_buffer_s = 600
    presence.update(sleeping=True)
    result = await ctx.gate.submit(ctx.gate.owner_request("info", "王同学发了私信", request_id="snd_alarm_test"))
    await ctx.gate.drain_voice_announcements()
    assert result.status == "sent"
    assert json.loads(calls[-1].content)["bypass_sleep"] is True
    assert json.loads(calls[-1].content)["text"] == "起床啦，王同学发了私信。"
    assert [req.extensions["timeout"]["read"] for req in calls] == [1.5, 20.0]
    assert ctx.gate.meta_get(L2_PENDING_PREFIX + result.id) is None


@pytest.mark.parametrize("owner_replied", [True, False])
async def test_l2_buffers_then_cancels_or_speaks_on_duty_tick(ctx, voice_bridge, monkeypatch, owner_replied):
    _, calls = voice_bridge
    ctx.config.current.notify.voice_bypass.l2_buffer_s = VoiceBypassConfig().l2_buffer_s
    sent_at = ctx.now()
    now = sent_at
    monkeypatch.setattr(ctx, "now", lambda: now)
    request = await ctx.gate.notify_owner("important", "王同学发送了私人报告 https://example.test/private")
    await ctx.gate.drain_voice_announcements()
    key = L2_PENDING_PREFIX + request.id
    due_at = sent_at + timedelta(minutes=10)
    assert request.status == "sent" and calls == []
    saved = ctx.gate.meta_get(key)
    assert saved is not None
    assert saved["request_id"] == request.id
    assert saved["text"] == "提醒一下，王同学发送了私人报告。"
    assert saved["sent_at"] == sent_at.isoformat() and saved["due_at"] == due_at.isoformat()
    assert saved["places"] == ctx.gate.resolve_target(request)[:1]
    now = due_at - timedelta(seconds=30)
    if owner_replied:
        owner = ctx.owner()
        acct = owner.accounts[0]
        ctx.store.events.put(Event(id=new_id("evt"), kind="message", dedup_key="unrelated:owner:grp",
            channel_id=acct.channel_id, place=Place(id="unrelated-group", kind="group", title="闲聊群"),
            sender=Sender(account=acct.account, display_name=owner.name),
            bat_id=new_id("bat"), occurred_at=now, received_at=now))
    else:
        ctx.store.events.put(Event(id=new_id("evt"), kind="message", dedup_key="sim_wechat:stranger:l2-reply",
            channel_id="sim_wechat", sender=Sender(account="stranger", display_name="路人"),
            bat_id=new_id("bat"), occurred_at=now, received_at=now))
    await ctx.gate.flush_pending_voice_nudges()
    assert calls == []
    assert bool(ctx.gate.meta_get(key)) is not owner_replied

    now = due_at
    await ctx.duty.run_once()
    assert ctx.gate.meta_get(key) is None
    if owner_replied:
        assert calls == []
    else:
        assert [call.url.path for call in calls] == ["/presence", "/voice/announce"]
        assert json.loads(calls[-1].content) == {
            "request_id": request.id, "text": "提醒一下，王同学发送了私人报告。",
            "mode": "normal", "bypass_sleep": False,
        }


async def test_l2_expires_without_presence_query(ctx, voice_bridge, monkeypatch):
    _, calls = voice_bridge
    ctx.config.current.notify.voice_bypass.l2_buffer_s = 600
    sent_at = ctx.now()
    monkeypatch.setattr(ctx, "now", lambda: sent_at)
    request = await ctx.gate.notify_owner("important", "提醒")
    await ctx.gate.drain_voice_announcements()
    monkeypatch.setattr(ctx, "now", lambda: sent_at + timedelta(minutes=71))
    await ctx.gate.flush_pending_voice_nudges()
    assert calls == [] and ctx.gate.meta_get(L2_PENDING_PREFIX + request.id) is None


@pytest.mark.parametrize(("origin", "topic", "expected_mode"), [
    ("group", "alarm", None), ("mixed", "alarm", None), ("stranger", None, None),
    ("owner", None, "normal"), ("owner", "alarm", "alarm"), ("duty", "alarm", "alarm"),
])
async def test_node_notify_owner_sends_text_and_checks_voice_origin(ctx, active_delivery, adapter_mock,
                                                            voice_bridge, origin, topic, expected_mode):
    node, delivery = active_delivery
    presence, calls = voice_bridge
    presence["sleeping"] = topic == "alarm"
    ctx.config.current.notify.voice_bypass.alarm_timeout_s = 12.0
    owner = Event(id=new_id("evt"), kind="message", dedup_key="console:owner",
        channel_id="console", place=Place(id="owner", kind="direct", title="控制台"),
        sender=Sender(account="console-owner", display_name="本人"), bat_id=delivery.trace_id,
        occurred_at=ctx.now(), received_at=ctx.now())
    stranger = owner.model_copy(update={"id": new_id("evt"), "dedup_key": "sim_wechat:stranger",
        "channel_id": "sim_wechat", "sender": Sender(account="stranger", display_name="路人")})
    if origin == "group":
        owner.place = Place(id="group", kind="group", title="群聊")
        delivery.reply_place = None
    if origin == "duty":
        duty, _ = await ctx.duty.emit("sched:bedtime:2026-11-26T22:00:00+08:00",
                                      {"to": "director", "type": "schedule"})
        delivery.events = [duty]
    else:
        delivery.events = {"mixed": [stranger, owner], "stranger": [stranger]}.get(origin, [owner])
    ctx.store.deliveries.put(delivery)

    result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="voice-notify",
        name="outbox.send", arguments={"kind": "notify_owner", "target": {"owner_tier": "important", "topic": topic},
                                        "content": [{"type": "text", "text": "起床提醒"}]}))
    await ctx.gate.drain_voice_announcements()
    assert result["status"] == "sent"
    (_, _, route, snd_id), (message, _) = next(iter(adapter_mock.sent.items()))
    assert (route, snd_id, message.content[0].text) == ("/sim_wechat", result["snd_id"], "起床提醒")
    if expected_mode:
        assert [req.url.path for req in calls] == ["/presence", "/voice/announce"]
        assert json.loads(calls[-1].content)["mode"] == expected_mode
        assert json.loads(calls[-1].content)["bypass_sleep"] == (expected_mode == "alarm")
        assert [req.extensions["timeout"]["read"] for req in calls] == [
            1.5, 12.0 if expected_mode == "alarm" else 1.5]
    else:
        assert calls == []


@pytest.mark.parametrize("dlv_id", [None, "dlv_missing"])
async def test_node_notify_owner_skips_voice_without_resolved_delivery(ctx, voice_bridge, dlv_id):
    _, calls = voice_bridge
    request = ctx.gate.owner_request("important", "提醒", topic="alarm")
    request = request.model_copy(update={"from_node": ctx.nodes.director().id, "dlv_id": dlv_id})
    if dlv_id is None:
        # SendRequest rejects a node request without dlv_id before it can reach submit.
        await ctx.gate._maybe_voice_announce(request)
    else:
        assert (await ctx.gate.submit(request)).status == "sent"
        await ctx.gate.drain_voice_announcements()
    assert calls == []


def test_voice_bypass_default_timeouts():
    cfg = VoiceBypassConfig()
    assert (cfg.timeout_s, cfg.alarm_timeout_s) == (4.0, 20.0)


@pytest.mark.parametrize("case", ["absent", "disabled", "tier", "blocked_notice", "console_alert",
                                  "dry_run", "failed", "unknown", "place_target", "not_owner_notice"])
async def test_voice_skips_ineligible_sends(ctx, voice_bridge, case):
    _, calls = voice_bridge
    cfg = ctx.config.current.notify.voice_bypass
    prefix = {"blocked_notice": BLOCK_NOTICE_PREFIX, "console_alert": OPS_CONSOLE_ALERT_PREFIX}.get(case)
    request = ctx.gate.owner_request("info" if case == "tier" else "important",
        "提醒",
        request_id=prefix + "test" if prefix else None)
    if case == "absent":
        ctx.config.current.notify.voice_bypass = None
    elif case == "disabled":
        cfg.enabled = False
    elif case == "dry_run":
        ctx.config.current.gate.dry_run = True
    elif case in ("failed", "unknown"):
        ctx.outbound.send = AsyncMock(return_value=request.model_copy(update={"status": case}))
    elif case == "place_target":
        request.target = PlaceTarget(place="console:owner")
    elif case == "not_owner_notice":
        request.kind = "say"

    expected = case if case in ("dry_run", "failed", "unknown") else "sent"
    assert (await ctx.gate.dispatch(request)).status == expected
    await ctx.gate.drain_voice_announcements()
    assert calls == []


@pytest.mark.parametrize(("path", "error", "logged"), [
    ("/presence", httpx.ConnectError, "ConnectError"),
    ("/presence", httpx.ReadTimeout, "ReadTimeout"),
    ("/presence", None, "JSONDecodeError"),
    ("/voice/announce", None, "HTTPStatusError"),
])
async def test_voice_bridge_failure_preserves_send(ctx, voice_bridge, monkeypatch, caplog, path, error, logged):
    presence, _ = voice_bridge

    def handle(request):
        if request.url.path != path:
            return httpx.Response(200, json=presence)
        if error:
            raise error("private bridge detail", request=request)
        return httpx.Response(200 if path == "/presence" else 503, text="private bridge detail")

    monkeypatch.setattr(ctx.gate, "_voice_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(handle), trust_env=False))
    result = await ctx.gate.notify_owner("important", "提醒")
    await ctx.gate.drain_voice_announcements()
    assert result.status == ctx.store.sends.require(result.id).status == "sent"
    assert result.last_error is None
    assert logged in caplog.text and "private bridge detail" not in caplog.text


async def test_forwarded_owner_delivery_sends_text_but_skips_voice(ctx, voice_bridge):
    _, calls = voice_bridge
    owner = ctx.owner()
    origin = Delivery(
        id=new_id("dlv"), trace_id="t_orig", node_id=ctx.nodes.director().id, events=[], expect="reply",
        person=DeliveryPerson(person_id=owner.id, name=owner.name, level=4),
    )
    forwarded = Delivery(
        id=new_id("dlv"), trace_id="t_fwd", node_id=ctx.nodes.director().id, events=[], expect="note",
        origin_dlv_id=origin.id,
        person=DeliveryPerson(person_id=owner.id, name=owner.name, level=4),
    )
    ctx.store.deliveries.put(origin)
    ctx.store.deliveries.put(forwarded)
    req = ctx.gate.owner_request("important", "转交提醒").model_copy(
        update={"from_node": ctx.nodes.director().id, "dlv_id": forwarded.id})
    result = await ctx.gate.dispatch(req)
    await ctx.gate.drain_voice_announcements()
    assert result.status == "sent"
    assert calls == []


async def test_l2_quoted_owner_activity_cancels_all_earlier_nudges(ctx, voice_bridge, monkeypatch):
    _, calls = voice_bridge
    ctx.config.current.notify.voice_bypass.l2_buffer_s = 600
    sent_at = ctx.now()
    now = sent_at
    monkeypatch.setattr(ctx, "now", lambda: now)

    req1 = await ctx.gate.notify_owner("important", "重要事项一")
    await ctx.gate.drain_voice_announcements()
    req2 = await ctx.gate.notify_owner("important", "重要事项二")
    await ctx.gate.drain_voice_announcements()
    p1 = ctx.gate.meta_get(L2_PENDING_PREFIX + req1.id)
    p2 = ctx.gate.meta_get(L2_PENDING_PREFIX + req2.id)
    assert p1 and p2
    # Simulate distinct channel_message_ids & fallback route on req2
    p1["message_id"] = "msg_1"
    p2["message_id"] = "msg_2"
    ctx.gate.meta_put(L2_PENDING_PREFIX + req1.id, p1)
    ctx.gate.meta_put(L2_PENDING_PREFIX + req2.id, p2)

    owner = ctx.owner()
    target_ch, target_place = p1["places"][0].split(":", 1)
    reply_acct = next((a.account for a in owner.accounts if a.channel_id == target_ch), "console-owner")
    # The owner is active even when replying to one particular message.
    now = sent_at + timedelta(minutes=2)
    ctx.store.events.put(Event(id=new_id("evt"), kind="message", dedup_key="reply:owner:only-msg1",
        channel_id=target_ch, place=Place(id=target_place, kind="direct", title="私聊"),
        sender=Sender(account=reply_acct, display_name=owner.name),
        reply_to="msg_1", bat_id=new_id("bat"), occurred_at=now, received_at=now))
    now = sent_at + timedelta(minutes=10)
    await ctx.gate.flush_pending_voice_nudges()
    assert ctx.gate.meta_get(L2_PENDING_PREFIX + req1.id) is None
    assert ctx.gate.meta_get(L2_PENDING_PREFIX + req2.id) is None
    assert calls == []

    # Fallback route recorded by store.remember_send_route -> reply in console cancels it
    calls.clear()
    now = sent_at + timedelta(minutes=20)
    req3 = ctx.gate.owner_request("important", "备用渠道通知")
    ctx.store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
                         (f"send_route:{req3.id}", "console:owner"))
    ctx.outbound.send = AsyncMock(return_value=req3.model_copy(update={"status": "sent", "channel_message_id": "msg_3"}))
    await ctx.gate.dispatch(req3)
    await ctx.gate.drain_voice_announcements()
    p3 = ctx.gate.meta_get(L2_PENDING_PREFIX + req3.id)
    assert p3["places"] == ["console:owner"] and p3["message_id"] == "msg_3"
    now = sent_at + timedelta(minutes=22)
    ctx.store.events.put(Event(id=new_id("evt"), kind="message", dedup_key="reply:console:msg3",
        channel_id="console", sender=Sender(account="console-owner", display_name="本人"),
        bat_id=new_id("bat"), occurred_at=now, received_at=now))
    now = sent_at + timedelta(minutes=31)
    await ctx.gate.flush_pending_voice_nudges()
    assert ctx.gate.meta_get(L2_PENDING_PREFIX + req3.id) is None
    assert calls == []


async def test_l2_coalesces_due_nudges_and_ignores_passive_owner_activity(ctx, voice_bridge, monkeypatch):
    _, calls = voice_bridge
    ctx.config.current.notify.voice_bypass.l2_buffer_s = 600
    start = now = ctx.now()
    monkeypatch.setattr(ctx, "now", lambda: now)
    first = await ctx.gate.notify_owner("important", "事项一")
    await ctx.gate.drain_voice_announcements()
    second = await ctx.gate.notify_owner("important", "事项二")
    await ctx.gate.drain_voice_announcements()
    now = start + timedelta(minutes=2)
    ctx.store.events.put(Event(id=new_id("evt"), kind="message", dedup_key="passive-owner",
        channel_id="wechat_owner", seen_from="owner", from_self=True, passive_system=True,
        bat_id=new_id("bat"), occurred_at=now, received_at=now))
    later = await ctx.gate.notify_owner("important", "事项三")
    await ctx.gate.drain_voice_announcements()

    now = start + timedelta(minutes=10)
    await ctx.gate.flush_pending_voice_nudges()
    await ctx.gate.flush_pending_voice_nudges()
    assert [call.url.path for call in calls] == ["/presence", "/voice/announce"]
    assert all(ctx.gate.meta_get(L2_PENDING_PREFIX + item.id) is None for item in (first, second))
    assert ctx.gate.meta_get(L2_PENDING_PREFIX + later.id)


@pytest.mark.parametrize("channel", ["wechat_owner", "wechat", "qq_owner", "qq", "tg", "console"])
def test_any_device_owner_activity_cancels_without_place_or_quote(ctx, monkeypatch, channel):
    start = now = ctx.now()
    monkeypatch.setattr(ctx, "now", lambda: now)
    now += timedelta(seconds=1)
    ctx.store.events.put(Event(id=new_id("evt"), kind="message", dedup_key=f"owner:{channel}",
        channel_id=channel, seen_from="owner", from_self=True, reply_to="unrelated",
        bat_id=new_id("bat"), occurred_at=now, received_at=now))
    assert ctx.gate._owner_messaged_after(start, ["wechat:other"], message_id="original", peer_count=2)


async def test_archived_sleep_suppresses_voice_until_departure_except_explicit_alarm(ctx, voice_bridge, monkeypatch):
    _, calls = voice_bridge
    cfg = ctx.config.current.notify.voice_bypass
    cfg.l2_buffer_s, cfg.alarm_topics, cfg.alarm_prefixes = 600, [], []
    start = now = ctx.now()
    monkeypatch.setattr(ctx, "now", lambda: now)
    pending = await ctx.gate.notify_owner("important", "已缓冲")
    await ctx.gate.drain_voice_announcements()

    def home(transition):
        ctx.store.events.put(Event(id=new_id("evt"), kind="message", dedup_key=f"ops:home:{transition}:test",
            channel_id="ops", place=Place(id="home", kind="direct", title="家居"),
            bat_id=new_id("bat"), occurred_at=now, received_at=now))

    now = start + timedelta(minutes=5)
    home("sleep_start")
    now = start + timedelta(minutes=10)
    await ctx.gate.flush_pending_voice_nudges()
    cfg.l2_buffer_s = 0
    await ctx.gate.notify_owner("important", "普通消息")
    await ctx.gate.drain_voice_announcements()
    assert calls == [] and ctx.gate.meta_get(L2_PENDING_PREFIX + pending.id)
    await ctx.gate.notify_owner("info", "闹钟", topic="叫醒")
    await ctx.gate.drain_voice_announcements()
    assert json.loads(calls[-1].content)["bypass_sleep"] is True
    now += timedelta(minutes=1)
    home("left")
    await ctx.gate.flush_pending_voice_nudges()
    assert json.loads(calls[-1].content)["request_id"] == pending.id
