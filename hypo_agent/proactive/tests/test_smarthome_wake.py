from datetime import datetime, timedelta
import json

import httpx
import pytest

from adapters.readonly_real.works import Works
from adapters.smarthome.alarms import AlarmSetArgs, AlarmStore, AlarmSync, PreviewSet
from adapters.smarthome.ledger import Ledger
from hypo_agent.config.models import VoiceBypassConfig
from hypo_agent.console.ops_events import ingest_ops_event
from hypo_agent.proactive import smarthome_wake as wake
from hypo_agent.schema import OpsEventRequest


def at(hour, minute=0, *, day=27):
    return datetime(2026, 11, day, hour, minute, tzinfo=wake.SHANGHAI)


def wake_bridge_response(request):
    if request.url.path == "/alarms":
        return httpx.Response(200, json={"items": []})
    if request.url.path == "/alarms/sync":
        return httpx.Response(200, json=json.loads(request.content))
    if request.url.path == "/voice/announce":
        return httpx.Response(200, json={"spoken": True})
    return httpx.Response(200, json={"ok": True})


@pytest.mark.parametrize(("sleep_start", "expected"), [
    (None, at(12, 30)), (at(1, 30), at(12, 30)), (at(4, 20), at(13, 20)),
])
def test_sleep_duration_and_noon_floor(sleep_start, expected):
    assert wake.compute_wake_plan(sleep_start, [], at(6)).wake_at == expected


@pytest.mark.parametrize(("title", "start", "departure", "alarm"), [
    ("看刘医生的预约", at(10, 30), 30, at(9, 40)),
    ("和王同学打乒乓球", at(11), 45, at(10)),
    ("Pilates with Zhang", at(13), 35, at(12, 10)),
    ("去银行拿招商卡", at(12), 50, at(11, 10)),
    ("Off-campus", at(12), 50, at(11, 10)),
    ("预约", at(15), 30, at(13)),
])
def test_early_commitment_and_dynamic_departure(title, start, departure, alarm):
    event = wake.TimedEvent("event", start, title)
    assert wake.estimate_lead_minutes(event) == departure
    assert event.remind_at == start - timedelta(minutes=departure)
    assert wake.compute_wake_plan(at(4), [event], at(6)).wake_at == alarm


def test_overnight_ppt_shortens_sleep_with_morning_guard():
    event = wake.TimedEvent("slide", at(16, day=28), "下午 PPT")
    plan = wake.compute_wake_plan(None, [event], at(23), deferred_task_minutes=45)
    assert plan.wake_at == at(9, 45, day=28)
    assert wake.compute_wake_plan(at(21, day=26), [], at(4), deferred_task_minutes=60).wake_at == at(12, 30)
    assert wake.compute_wake_plan(at(21, 30, day=26), [], at(4), deferred_task_minutes=60).wake_at == at(6)


def test_lights_off_preview_is_summarized_from_the_wake_day():
    events = [wake.TimedEvent("bank", at(12, day=28), "去银行拿招行卡"),
              wake.TimedEvent("class", at(13, day=28), "和徐教练上普拉提"),
              wake.TimedEvent("appointment", at(14, day=28), "见张先生谈银行卡密码"),
              wake.TimedEvent("ignore", at(7), "过去的安排")]
    plan = wake.compute_wake_plan(None, events, at(22))
    assert plan.wake_at == at(11, 10, day=28)
    assert plan.preview == "晚安。明天中午十二点要去银行，下午一点要上普拉提课，下午两点有日程，我会在早上十一点十分叫你起床。"
    assert not any(word in plan.preview for word in ("招行卡", "徐教练", "张先生", "密码"))
    alarm = AlarmSync.model_validate({"alarms": [plan.alarm()]}).alarms[0]
    assert (alarm.source, alarm.fire_at, alarm.text, alarm.volume, alarm.max_rings, alarm.snooze_minutes) == (
        "smart_wake", at(11, 10, day=28), "起床啦，今天第一项是中午十二点的去银行拿招行卡，之后还有 2 项。", 0.65, 3, 5)
    assert wake.compute_wake_plan(None, [], at(22)).alarm()["text"] == wake.WAKE_TEXT


@pytest.fixture
def smart_home(ctx, monkeypatch):
    ctx.config.current.notify.voice_bypass = VoiceBypassConfig(enabled=True)
    today, tomorrow = "2026-11-27", "2026-11-28"
    works_calls = []

    def works(request):
        works_calls.append(request.url.path)
        return httpx.Response(200, json={"data": {"schemaVersion": 1, "projects": [], "deadlines": [],
            "events": [{"id": "ping", "date": today, "time": "17:00", "title": "和陈女士打乒乓球"}],
            "tasks": [{"id": "slides", "date": tomorrow, "title": "编辑 PPT", "notes": "起床提前 45 分钟"}]}})

    monkeypatch.setattr(wake, "Works", lambda settings: Works(settings, transport=httpx.MockTransport(works)))
    return works_calls


async def test_duty_reads_archived_sleep_and_syncs_real_bridge_payload(ctx, monkeypatch, smart_home):
    monkeypatch.setattr(ctx, "now", lambda: at(3, 40))
    await ingest_ops_event(ctx, OpsEventRequest(dedup_key="home:sleep_start:test", topic="home", source="smarthome",
                                               severity="info", text="开始睡眠"))
    calls = {}

    def bridge(request):
        if request.url.path == "/presence":
            return httpx.Response(200, json={"ha_ready": True, "at_home": True, "sleeping": True})
        if request.content:
            calls[request.url.path] = json.loads(request.content)
        return wake_bridge_response(request)

    monkeypatch.setattr(wake, "bridge_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(bridge)))
    await ctx.duty.sync_smart_home(at(6))
    alarms = AlarmSync.model_validate(calls["/alarms/sync"]).alarms
    assert [alarm.fire_at for alarm in alarms] == [at(12, 40), at(9, 45, day=28)]
    preview = PreviewSet.model_validate(calls["/preview/set"])
    assert (preview.date, preview.wake_summary) == ("2026-11-28", "早上九点四十五分")
    assert preview.wake_summary in preview.text
    assert smart_home == ["/api/state"]


async def test_duty_sync_keeps_manual_wake_override_and_still_updates_preview(ctx, monkeypatch, smart_home, tmp_path):
    now = at(6)
    store = AlarmStore(Ledger(tmp_path / "bridge.sqlite3"))
    override = store.set_manual(
        AlarmSetArgs(id="smart_wake:2026-11-27", fire_at=at(9), text="起床"), now,
    )
    previews = []

    def bridge(request):
        if request.url.path == "/presence":
            return httpx.Response(200, json={"sleeping": True})
        if request.url.path == "/alarms":
            return httpx.Response(200, json={"items": store.items(True)})
        if request.url.path == "/alarms/sync":
            saved, _ = store.sync(AlarmSync.model_validate_json(request.content), now)
            return httpx.Response(200, json={"alarms": saved})
        if request.url.path == "/preview/set":
            previews.append(PreviewSet.model_validate_json(request.content))
        return wake_bridge_response(request)

    monkeypatch.setattr(wake, "bridge_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(bridge)))
    await ctx.duty.sync_smart_home(now)
    today, tomorrow = store.items(False)
    assert today == override
    assert tomorrow["id"] == "smart_wake:2026-11-28"
    assert [preview.date for preview in previews] == ["2026-11-28"]
    assert ctx.duty.smart_wake.last_sync_at == now


async def test_departure_requires_awake_at_home_and_dedupes_across_duty_lifetimes(ctx, monkeypatch, smart_home):
    presence = {"ha_ready": True, "at_home": False, "sleeping": False}
    speech = []

    def bridge(request):
        if request.url.path == "/presence":
            return httpx.Response(200, json=presence)
        if request.url.path == "/voice/announce":
            speech.append(json.loads(request.content))
            if len(speech) == 1:
                raise httpx.ReadTimeout("reply lost", request=request)
        return wake_bridge_response(request)

    monkeypatch.setattr(wake, "bridge_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(bridge)))
    for minute, state in ((14, {}), (15, {}), (16, {"at_home": True, "sleeping": True}),
                          (17, {"sleeping": False}), (18, {})):
        presence.update(state)
        await ctx.duty.sync_smart_home(at(16, minute))
    assert speech == [speech[0]] * 2
    assert speech[0]["text"] == "提醒一下，再过四十三分钟该打乒乓球了。"
    assert speech[0]["mode"] == "normal" and speech[0]["bypass_sleep"] is False
    assert smart_home == ["/api/state"]

    await wake.SmartWake(ctx).run(at(16, 19))
    assert len(speech) == 2 and smart_home == ["/api/state", "/api/state"]


async def test_duty_tolerates_bridge_outage_and_retries_after_short_backoff(ctx, monkeypatch, smart_home):
    attempts = []

    def offline(request):
        attempts.append(request.url.path)
        raise httpx.ConnectError("offline", request=request)

    monkeypatch.setattr(wake, "bridge_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(offline)))
    for now in (at(12), at(12) + timedelta(seconds=30), at(12, 1)):
        await ctx.duty.sync_smart_home(now)
    assert attempts == ["/presence", "/presence"]
    assert smart_home == ["/api/state", "/api/state"]
    assert ctx.duty.smart_wake.last_sync_at is None


@pytest.mark.parametrize("failure", ["http_503", "missing_alarm", "wrong_fire_at"])
async def test_bad_alarm_sync_does_not_write_preview_or_advance_watermark(ctx, monkeypatch, smart_home, failure):
    calls = []

    def bridge(request):
        calls.append(request.url.path)
        if request.url.path == "/presence":
            return httpx.Response(200, json={"sleeping": True})
        if request.url.path == "/alarms/sync" and calls.count("/alarms/sync") == 1:
            if failure == "http_503":
                return httpx.Response(503, json={"error": "temporarily unavailable"})
            alarms = json.loads(request.content)["alarms"] if failure == "wrong_fire_at" else []
            if alarms:
                alarms[0]["fire_at"] = at(11).isoformat()
            return httpx.Response(200, json={"alarms": alarms})
        return wake_bridge_response(request)

    monkeypatch.setattr(wake, "bridge_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(bridge)))
    smart_wake = ctx.duty.smart_wake
    await smart_wake.run(at(10))
    assert calls == ["/presence", "/alarms", "/alarms/sync"]
    assert smart_wake.last_sync_at is None and smart_wake.sync_failed_at == at(10)
    await smart_wake.run(at(10, 1))
    assert calls[-2:] == ["/alarms/sync", "/preview/set"]
    assert smart_wake.last_sync_at == at(10, 1) and smart_wake.sync_failed_at is None


@pytest.mark.parametrize(("previous_status", "sleeping", "expected"), [
    ("scheduled", True, at(11, 21)), ("acked", True, None), ("scheduled", False, None),
])
async def test_schedule_shift_keeps_catch_up_alarm(ctx, monkeypatch, smart_home, previous_status, sleeping, expected):
    schedule = {"time": "13:00"}

    async def agenda(*_):
        return {"events": [{"id": "event", "date": "2026-11-27", "title": "去银行", **schedule}]}

    synced = []

    def bridge(request):
        if request.url.path == "/presence":
            return httpx.Response(200, json={"ha_ready": True, "at_home": True, "sleeping": sleeping})
        if request.url.path == "/alarms":
            items = [alarm | {"status": previous_status} for alarm in synced[-1]] if synced else []
            return httpx.Response(200, json={"items": items})
        if request.url.path == "/alarms/sync":
            synced.append(json.loads(request.content)["alarms"])
        return wake_bridge_response(request)

    monkeypatch.setattr(wake, "load_works_agenda", agenda)
    monkeypatch.setattr(wake, "bridge_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(bridge)))
    await ctx.duty.sync_smart_home(at(11, 10))
    schedule["time"] = "12:00"
    await ctx.duty.sync_smart_home(at(11, 20))
    assert synced[0][0]["fire_at"] == at(12, 10).isoformat()
    assert [alarm["fire_at"] for alarm in synced[1] if alarm["id"] == "smart_wake:2026-11-27"] == (
        [expected.isoformat()] if expected else [])


async def test_departure_retries_after_bridge_confirms_it_did_not_speak(ctx, monkeypatch, smart_home):
    attempts = {}

    def bridge(request):
        if request.url.path == "/presence":
            return httpx.Response(200, json={"ha_ready": True, "at_home": True, "sleeping": False})
        if request.url.path == "/voice/announce":
            payload = json.loads(request.content)
            result = attempts.setdefault(payload["request_id"], {"spoken": bool(attempts)})
            return httpx.Response(200, json=result)
        return wake_bridge_response(request)

    monkeypatch.setattr(wake, "bridge_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(bridge)))
    await ctx.duty.sync_smart_home(at(16, 20))
    (key, value), = ctx.store.db.execute("SELECT key, value FROM meta WHERE key GLOB 'home:departure:*'").fetchall()
    assert value != "sent"
    await wake.SmartWake(ctx).run(at(16, 21))
    assert ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone() == ("sent",)
    await ctx.duty.sync_smart_home(at(16, 22))
    assert list(attempts.values()) == [{"spoken": False}, {"spoken": True}]


async def test_preview_keeps_the_same_bedtime_after_midnight(ctx, monkeypatch, smart_home):
    previews = []

    def bridge(request):
        if request.url.path == "/presence":
            return httpx.Response(200, json={"ha_ready": True, "at_home": True, "sleeping": False})
        if request.url.path == "/preview/set":
            previews.append(PreviewSet.model_validate_json(request.content))
        return wake_bridge_response(request)

    monkeypatch.setattr(wake, "bridge_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(bridge)))
    for now in (at(23, 50), at(0, 10, day=28), at(4, day=28)):
        await ctx.duty.sync_smart_home(now)
    assert [preview.date for preview in previews] == ["2026-11-28", "2026-11-28", "2026-11-29"]
    assert previews[0].wake_summary == previews[1].wake_summary


async def test_preview_uses_manual_override_and_omits_cancelled_wake_and_sync_sends_source(ctx, monkeypatch, smart_home):
    sync_bodies = []
    previews = []
    mode = {"case": "manual_override"}

    def bridge(request):
        if request.url.path == "/presence":
            return httpx.Response(200, json={"ha_ready": True, "at_home": True, "sleeping": False})
        if request.url.path == "/alarms":
            if mode["case"] == "manual_override":
                return httpx.Response(200, json={"items": [{
                    "id": "smart_wake:2026-11-28",
                    "fire_at": "2026-11-28T00:00:00+00:00",  # 08:00 Asia/Shanghai
                    "source": "manual",
                    "status": "scheduled",
                }]})
            if mode["case"] == "cancelled":
                return httpx.Response(200, json={"items": [{
                    "id": "smart_wake:2026-11-28",
                    "fire_at": "2026-11-28T00:00:00+00:00",
                    "source": "smart_wake",
                    "status": "cancelled",
                    "cancelled_by": "user",
                }]})
        if request.url.path == "/alarms/sync":
            body = json.loads(request.content)
            sync_bodies.append(body)
            return httpx.Response(200, json={"alarms": body["alarms"]})
        if request.url.path == "/preview/set":
            previews.append(PreviewSet.model_validate_json(request.content))
            return httpx.Response(200, json={"ok": True})
        return wake_bridge_response(request)

    monkeypatch.setattr(wake, "bridge_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(bridge)))

    # Case 1: manual override at 08:00 tomorrow -> preview reflects 早上八点, and sync carries source='smart_wake' even when alarms=[]
    await wake.SmartWake(ctx).run(at(22, 0))
    assert sync_bodies[-1] == {"alarms": [], "source": "smart_wake"}
    assert previews[-1].date == "2026-11-28"
    assert previews[-1].wake_summary == "早上八点"
    assert "早上八点叫你起床" in previews[-1].text

    # Case 2: tomorrow's smart_wake cancelled by user -> preview omits wake promise and wake_summary is None
    mode["case"] = "cancelled"
    await wake.SmartWake(ctx).run(at(22, 15))
    assert sync_bodies[-1] == {"alarms": [], "source": "smart_wake"}
    assert previews[-1].date == "2026-11-28"
    assert previews[-1].wake_summary is None
    assert "叫你起床" not in previews[-1].text
