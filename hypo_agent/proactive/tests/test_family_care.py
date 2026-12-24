from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import ValidationError

from adapters.readonly_real.config import Settings
from adapters.readonly_real.works import Works
from hypo_agent.config.loader import load
from hypo_agent.config.models import FamilyCareConfig
from hypo_agent.config.runtime import Schedule
from hypo_agent.duty import Duty
from hypo_agent.proactive import SCHEDULE_TYPES, cli
from hypo_agent.proactive.family_care import run_family_care
from hypo_agent.proactive.llm import LlmResponse
from hypo_agent.proactive.state import State, stable_key
from hypo_agent.schema import Batch, Content, Event, Person, Place, Sender, new_id
from hypo_agent.store import Store

AT = datetime(2026, 11, 24, 12, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
TARGET = "wechat:family@chatroom"
OWNER_PLACE = "wechat_owner:family@chatroom"


def model_output(topic="打球-11月24日", message="你们买东西顺利吗？", **kwargs):
    return LlmResponse(json.dumps({"should_send": True, "topic_key": topic, "message": message,
                                  "candidate_ids": [0], "mention_owner": False, "reason": "", **kwargs}, ensure_ascii=False), "family", "test")


@pytest.fixture
def family(tmp_path):
    path = tmp_path / "core"
    store = Store(path)
    store.persons.put(Person(id="owner", name="小满", is_owner=True,
                             accounts=[{"channel_id": "wechat", "account": "owner-account"}]))

    def add(text, *, channel="wechat", place="family@chatroom", account="parent", from_self=False,
            seen_from="assistant", when=AT - timedelta(minutes=30), batch_only=False, received=None, **fields):
        batch = Batch(id=new_id("bat"), place_key=f"{channel}:{place}", event_ids=[], opened_at=when, status="closed")
        event_id = new_id("evt")
        batch.event_ids.append(event_id)
        store.batches.put(batch)
        store.events.put(Event(id=event_id, kind="message", dedup_key=event_id, occurred_at=when,
                               received_at=received or when, channel_id=None if batch_only else channel,
                               seen_from=seen_from, from_self=from_self, bat_id=batch.id,
                               place=None if batch_only else Place(id=place, kind="group", title="测试群名称"),
                               sender=Sender(account=account, display_name="测试昵称"),
                               content=[Content(type="text", text=text)], **fields))
        return event_id

    def config(**kwargs):
        return FamilyCareConfig(enabled=True, model="test/family", owner_mention_name="林小满",
                                target_place=TARGET, owner_place_key=OWNER_PLACE,
                                state_db_path=str(tmp_path / "state.db"), **kwargs)

    options = {"core_path": path / "core.db", "model_invoke": AsyncMock(return_value=model_output()),
               "sender": AsyncMock(return_value=True)}
    yield SimpleNamespace(add=add, store=store, config=config, options=options, state=State(tmp_path / "state.db"))
    store.close()


def calendar(events, tasks=None, deadlines=None):
    def response(request):
        assert (request.method, request.url.path) == ("GET", "/api/state")
        return httpx.Response(200, json={"data": {"schemaVersion": 1, "projects": [], "deadlines": deadlines or [],
            "events": events, "tasks": tasks or []}})
    return Works(Settings(), transport=httpx.MockTransport(response))


async def stage(family, cfg, at=AT, **kwargs):
    result = await run_family_care(cfg, {}, at=at, **family.options, **kwargs)
    assert result.get("scheduled"), result
    due = datetime.fromisoformat(result["deliver_at"])
    assert due > at and due.minute not in (0, 15)
    return due


def prompt(family):
    return json.loads(family.options["model_invoke"].await_args.args[3])


async def test_shares_positive_updates_and_family_hooks_with_rate_limits(family):
    ref = new_id("evt")
    family.add("刚打完球，今天手感很好", place="other-group@chatroom", account="owner-account",
               when=AT - timedelta(minutes=2))
    family.add("明天打算去打球", place="other-group@chatroom", account="owner-account")
    family.add("凌晨做完了一项工作，但还是焦虑", place="other-group@chatroom", account="owner-account")
    family.add("昨天已经说过跑步的事啦", from_self=True)
    family.add("旧内容不能用", when=AT - timedelta(hours=50))
    family.add("回填太晚的内容", received=AT + timedelta(hours=2))
    family.add("别人群里的聊天不能用", place="unrelated@chatroom")
    works = calendar([], [dict(id="a", title="填表", done=True, date="2026-11-24", notes="内部备注")])
    options = family.options
    model, sender = options["model_invoke"], options["sender"]
    model.return_value = model_output(message=f"小满打球回来了。 {ref}", mention_owner=True)
    cfg = family.config(daily_cap=1)
    due = await stage(family, cfg, works=works)
    assert 18 <= (due - AT).total_seconds()/60 <= 48
    sender.assert_not_awaited()
    assert await run_family_care(cfg, {}, at=AT, works=works, **options) == {"waiting": True}
    assert await run_family_care(cfg, {}, at=due, works=works, **options) == {"sent": True}
    assert sender.await_args.args[:3] == ("wechat", "family@chatroom", "小满打球回来了。")
    model.assert_awaited_once()
    assert model.await_args.args[0] == cfg.model and model.await_args.kwargs == {"json_mode": True}
    data = prompt(family)
    assert [row["text"] for row in data["candidates"]] == ["刚打完球，今天手感很好"]
    assert [r["text"] for r in data["family_messages"]] == ["昨天已经说过跑步的事啦"]
    assert data["timeline"][0]["status"] == "done" and "内部备注" not in str(data)
    assert await run_family_care(cfg, {}, at=due + timedelta(hours=5), **options) == {"skipped_daily_cap": True}
    assert await run_family_care(family.config(), {}, at=due + timedelta(hours=5), **options) == {"skipped_min_interval": True}
    recorded = family.state.read("SELECT day, topic_hash, message_hash FROM family_care_deliveries")
    assert len(recorded) == 1 and all(row[0] == "2026-11-24" and len(row[1]) == len(row[2]) == 64 for row in recorded)


@pytest.mark.parametrize("bad_text", [
    "小满昨晚熬夜了。", "小满最近焦虑。", "小满最近焦**虑**。", "账单也收到了。", "当心 CHATROOM 引用。",
    "password: " + "fake-" + "value", "Bearer " + "TestFixture" * 2,
])
async def test_guardrail_suppresses_unsafe_model_drafts(family, bad_text):
    family.add("我们打算周末去走走")
    options = family.options
    options["model_invoke"].return_value = model_output(message=bad_text)
    result = await run_family_care(family.config(works_origin=""), {}, at=AT, **options)
    assert result == {"blocked_by_guardrail": True}
    options["sender"].assert_not_awaited()
    assert not family.state.path.exists()


async def test_skips_empty_context_declines_and_non_strict_decision(family):
    options = family.options
    cfg = family.config(works_origin="")
    family.add("小满今天打了球。", from_self=True)
    family.add("刚遇上报错", account="owner-account")
    assert await run_family_care(cfg, {}, at=AT, **options) == {"skipped_no_context": True}
    options["model_invoke"].assert_not_awaited()

    family.add("家里周末可能去公园")
    options["model_invoke"].return_value = model_output("", "", should_send=False)
    assert await run_family_care(cfg, {}, at=AT, **options) == {"skipped_model_decision": True}
    options["model_invoke"].return_value = model_output(should_send="true")
    assert await run_family_care(cfg, {}, at=AT, **options) == {"skipped_invalid_decision": True}
    options["sender"].assert_not_awaited()
    assert not family.state.path.exists()


@pytest.mark.parametrize("failure", ["timeout", "http", "invalid_json", None])
async def test_weather_is_optional_and_fails_open(family, failure):
    family.add("后来打算去郊外走走")

    def weather(request):
        assert request.url.params["city"] == "上海"
        assert request.url.params["units"] == "metric"
        if failure == "timeout":
            raise httpx.ReadTimeout("mock timeout", request=request)
        if failure == "http":
            return httpx.Response(503)
        if failure == "invalid_json":
            return httpx.Response(200, text="{")
        return httpx.Response(200, json={"summary": "明天下午有阵雨"})

    cfg = family.config(works_origin="", city="上海", weather_url="https://weather.example.test/summary?units=metric")
    options = family.options
    result = await run_family_care(cfg, {}, at=AT.replace(hour=18), weather_transport=httpx.MockTransport(weather), **options)
    assert result["scheduled"]
    assert ("明天下午有阵雨" in str(prompt(family))) == (not failure)


async def test_dry_run_and_unconfirmed_delivery_retry_same_draft(family):
    family.add("我们下午出去买点东西")
    cfg = family.config(works_origin="")
    options = family.options
    sender, model = options["sender"], options["model_invoke"]
    assert (await run_family_care(cfg, {}, at=AT, dry_run=True, **options))["would_send"]
    sender.assert_not_awaited()
    assert not family.state.path.exists()
    due = await stage(family, cfg)
    sender.side_effect = [False, True]
    with pytest.raises(RuntimeError, match="family_care_send_unconfirmed"):
        await run_family_care(cfg, {}, at=due, **options)
    model.reset_mock()
    retry = datetime.fromisoformat(family.state.family_care_plan(TARGET)["deliver_at"])
    assert timedelta(minutes=5) <= retry - due <= timedelta(minutes=15)
    assert await run_family_care(cfg, {}, at=due + timedelta(seconds=30), **options) == {"waiting": True}
    assert await run_family_care(cfg, {}, at=retry, **options) == {"sent": True}
    model.assert_not_awaited()
    assert sender.await_args_list[0] == sender.await_args_list[1]
    assert family.state.family_care_plan(TARGET) is None


async def test_missing_core_and_unavailable_works_skip_without_calling_the_model(family, tmp_path):
    missing = tmp_path / "unavailable-core.db"
    cfg = family.config(core_db_path=str(missing))
    works = Works(Settings(), transport=httpx.MockTransport(lambda _: httpx.Response(503)))
    family.add("周末出去买东西")
    assert await run_family_care(cfg, {}, at=AT, works=works, **family.options) == {"skipped_no_context": True}
    family.options["model_invoke"].assert_not_awaited()
    assert not missing.exists()


def test_config_schedule_and_cli(demo_config, capsys):
    assert FamilyCareConfig().owner_mention_name == ""
    assert "family_care" in SCHEDULE_TYPES
    with pytest.raises(ValidationError):
        FamilyCareConfig(cron="bad")
    assert cli.main(["family-care", "--config-dir", str(demo_config), "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out) == {"disabled": True}
    path = demo_config / "proactive.yaml"
    path.write_text("family_care:\n  enabled: true\n  core_db_path: synthetic.db\n", encoding="utf-8")
    snapshot = load(demo_config)
    assert snapshot.proactive.family_care.core_db_path.name == "synthetic.db"
    duty = Duty(SimpleNamespace(config=SimpleNamespace(current=snapshot)))
    builtin = next(item for item in duty.schedule_items() if item.payload.get("type") == "family_care")
    assert (builtin.id, builtin.to, builtin.cron) == ("builtin:family_care", "core", "30 12,19 * * *")
    explicit = Schedule(id="custom", to="core", cron="0 18 * * *", payload={"type": "family_care"})
    snapshot.schedule.items.append(explicit)
    assert [item for item in duty.schedule_items() if item.payload.get("type") == "family_care"] == [explicit]


async def test_family_care_reuses_old_topic_and_keeps_mixed_context(family):
    previous = AT - timedelta(days=31)
    # A history row written before the delivery schema changed must still be considered.
    from hypo_agent.proactive.state import question_key
    with family.state.open() as db:
        db.execute("INSERT INTO family_care_sent VALUES(?,?,?,?,?)",
                   (TARGET, previous.isoformat(), previous.date().isoformat(),
                    question_key("周末安排", None), question_key("上一次的问候", None)))
    family.add("上次的故障处理完了，周末去逛逛 wxid_family_fixture")
    cfg = family.config(works_origin="")
    model = family.options["model_invoke"]
    payload = model_output(topic="周末安排", message="你们周末逛得开心吗？").text
    model.return_value = LlmResponse("模型结果\n```json\n" + payload + "\n```", "family", "test")
    due = await stage(family, cfg)
    assert await run_family_care(cfg, {}, at=due, **family.options) == {"sent": True}
    prompt = model.await_args.args[3]
    assert "上次的故障处理完了，周末去逛逛" in prompt and "wxid_family_fixture" not in prompt
    model.return_value = model_output(topic="周末安排", message="你们买到想要的东西了吗？")
    assert await run_family_care(cfg, {}, at=AT + timedelta(hours=8), **family.options) == {"skipped_duplicate": True}


async def test_preserves_people_mentions_reply_and_outbound(family):
    from hypo_agent.schema import PlaceTarget, SendContent, SendRequest
    family.store.persons.put(Person(id="father", name="爸爸", accounts=[dict(channel_id="wechat", account="dad")]))
    ref = family.add("周五我坐火车", account="dad")
    family.add("@爸爸 几点的车？\n[引用：周五我坐火车]", account="mom", reply_to=ref, mentions_owner=True)
    family.add("帮我查查展？", account="dad", mentions_assistant=True)
    send = SendRequest(id=new_id("snd"), trace_id="system", from_node="core", kind="say",
                       target=PlaceTarget(place=TARGET), content=[SendContent(type="text", text="展览周五开放")],
                       content_hash="hash", status="sent")
    family.store.sends.put(send)
    family.store.db.execute("INSERT INTO meta VALUES (?,?)", ("send_time_a4:" + send.id, AT.isoformat()))
    cfg = family.config(works_origin="", member_names={"mom": "妈妈"})
    family.options["model_invoke"].return_value = model_output(should_send=False)
    await run_family_care(cfg, {}, at=AT, **family.options)
    data = prompt(family)
    mom = next(r for r in data["family_messages"] if r["name"] == "妈妈")
    assert mom["reply_to"] == {"name": "爸爸", "text": "周五我坐火车"}
    assert mom["mentions"] == ["本人", "爸爸"] and "[引用：" in mom["text"]
    assert data["family_messages"][-1]["text"] == "展览周五开放"
    assert all("查查展" not in c["text"] for c in data["candidates"])


@pytest.mark.parametrize("action", ["填表", "预约", "报名", "联系教练", "写草稿", "计划", "没去"])
async def test_preparations_cannot_be_shared_as_attendance(family, action):
    title = action + "普拉提"
    family.add(title + "了", place="self", account="owner-account")
    event = dict(id="class", title=title, done=True, date="2026-11-24", time="10:00", end="11:00")
    works = calendar([event], [event])
    assert await run_family_care(family.config(), {}, works=works, at=AT, **family.options) == {"skipped_no_context": True}
    family.options["model_invoke"].assert_not_awaited()


def trip():
    return [
        dict(id="go", title="上海飞往西安", date="2026-11-22", time="14:00", end="16:00"),
        dict(id="back", title="西安→上海返程", date="2026-11-25", time="14:00", end="16:00"),
    ]


async def test_calendar_conflict_and_unfinished_event(family):
    family.add("今天还在开会")
    events = trip() + [
        dict(id="training", title="校队训练", location="上海体育馆", date="2026-11-24", time="09:00", end="11:00"),
        dict(id="class", title="普拉提", city="西安", date="2026-11-24", time="12:00", end="13:00", done=True),
    ]
    family.options["model_invoke"].return_value = model_output(message="小满去校队训练了")
    cfg = family.config(member_cities={"主人": "上海"})
    result = await run_family_care(cfg, {}, works=calendar(events), at=AT, **family.options)
    assert result == {"skipped_ungrounded": True}
    data = prompt(family)
    assert [r["text"] for r in data["candidates"]] == ["今天还在开会"]
    assert [r["city"] for r in data["timeline"]] == ["西安", "上海", "西安", "上海"]
    assert data["timeline"][-1]["end"] == "2026-11-25T16:00:00+08:00"


async def test_fact_survives_new_topic_body_day_and_evidence_source(family):
    works = calendar([dict(id="class", title="普拉提", time="11:20", end="12:30", date="2026-11-24")])
    cfg = family.config()
    model = family.options["model_invoke"]
    model.return_value = model_output("锻炼", "小满上完普拉提啦")
    due = await stage(family, cfg, works=works)
    assert await run_family_care(cfg, {}, works=works, at=due, **family.options) == {"sent": True}
    tomorrow = AT + timedelta(days=1)
    family.add("昨天上完普拉提了", when=tomorrow, account="owner-account", place="self")
    model.return_value = model_output("昨天的课", "小满昨天去练普拉提了")
    assert await run_family_care(cfg, {}, works=works, at=tomorrow, **family.options) == {"skipped_duplicate": True}
    assert family.state.read("SELECT source_type,event_date,canonical_topic,entity FROM family_care_facts") == [
        ("activity", "2026-11-24", "普拉提", "本人")]
    model.assert_awaited_once()


@pytest.mark.parametrize("collision", ["chat", "assistant", "news", "resolved", "expired"])
async def test_meeting_followup_rechecks_before_delivery(family, collision):
    family.add("我还在开会", account="mom")
    family.options["model_invoke"].return_value = model_output("妈妈的会", "妈妈，会开完了吗？")
    cfg = family.config(works_origin="", member_names={"mom": "妈妈"})
    due = await stage(family, cfg)
    assert (17, 40) <= (due.hour, due.minute) <= (18, 25)
    when = due - timedelta(minutes=3)
    if collision == "news":
        item = dict(id="news", batch_id="batch", url="https://example.org/news", text="今天的新闻",
                    due_at=when, expires_at=due + timedelta(hours=3))
        family.state.enqueue_radar_shares(TARGET, [item], max_pending=2, at=when)
        family.state.complete_radar_share("news", batch_id="batch", target=TARGET, url=item["url"], at=when)
    elif collision == "expired":
        due += timedelta(hours=3)
    elif collision == "resolved":
        family.add("会开完了", account="mom", when=when)
    else:
        family.add("好呀", from_self=collision == "assistant", when=when)
    result = await run_family_care(cfg, {}, at=due, **family.options)
    family.options["sender"].assert_not_awaited()
    if collision in ("resolved", "expired"):
        assert result["cancelled"] and not family.state.family_care_plan(TARGET)
    else:
        assert result["deferred"]
        retry = datetime.fromisoformat(result["deliver_at"])
        assert retry > when + timedelta(minutes=30) and retry.minute not in (0, 15)
        assert await run_family_care(cfg, {}, at=retry, **family.options) == {"sent": True}


async def test_weather_trip_multi_city_changes_and_return(family):
    family.add("我在北京出差", account="dad")
    cfg = family.config(member_cities={"妈妈": "武汉", "爸爸": "南京", "主人": "上海"},
                        member_names={"dad": "爸爸"}, weather_url="https://example.org/weather")
    seen = set()

    def response(request):
        city = request.url.params["city"]
        seen.add(city)
        return httpx.Response(200, json={"forecasts": [{"casts": [
            dict(date="2026-11-24", daytemp="18", dayweather="晴"),
            dict(date="2026-11-25", daytemp="11" if city == "武汉" else "18",
                 dayweather="小雨" if city == "上海" else "晴", daypower="6-7" if city == "北京" else "3")
        ]}]})

    opts = dict(works=calendar(trip()), weather_transport=httpx.MockTransport(response))
    family.options["model_invoke"].return_value = model_output("变天", "武汉降温，北京大风，上海返程有雨。",
                                                               candidate_ids=[1, 2, 3])
    due = await stage(family, cfg, AT.replace(hour=18), **opts)
    assert seen == {"武汉", "北京", "上海", "西安"}
    weather = {c["fact"][3]: c for c in prompt(family)["candidates"] if c["fact"][0] == "weather"}
    assert {k: v["members"] for k, v in weather.items()} == {"武汉": ["妈妈"], "北京": ["爸爸"], "上海": ["本人"]}
    assert "下降7℃" in weather["武汉"]["text"]
    assert (19, 20) <= (due.hour, due.minute) <= (20, 40)
    assert await run_family_care(cfg, {}, at=due, **opts, **family.options) == {"sent": True}
    assert len(family.state.read("SELECT * FROM family_care_facts")) == 3


async def test_weather_command_morning_and_clear_skipped(family, tmp_path):
    command = tmp_path / "hypo-map"
    cfg = family.config(works_origin="", member_cities={"妈妈": "武汉"}, weather_command=str(command))
    at = AT.replace(hour=7)
    family.options["model_invoke"].return_value = model_output("雨", "武汉今天有雨，妈妈带把伞吧。")
    for summary in ("晴", "小雨"):
        payload = json.dumps({"forecasts": [{"city": "武汉市", "casts": [
            {"date": "2026-11-24", "dayweather": summary, "nightweather": "晴", "daytemp": "18"}
        ]}]}, ensure_ascii=False)
        command.write_text(f"""#!/bin/sh
[ "$*" = "weather 武汉 --all" ] || exit 1
echo '{payload}'
""")
        command.chmod(0o700)
        if summary == "晴":
            assert await run_family_care(cfg, {}, at=at, **family.options) == {"skipped_no_context": True}
            family.options["model_invoke"].assert_not_awaited()
        else:
            due = await stage(family, cfg, at)
            assert due.hour == 8 and 10 <= due.minute <= 40


async def test_legacy_draft_never_delivered(family):
    with family.state.open() as db:
        db.execute("INSERT INTO family_care_pending VALUES(?,?,?,?)", (TARGET, "old", "old", "过时的内容"))
    assert await run_family_care(family.config(), {}, at=AT, **family.options) == {"cancelled": "undated_legacy_draft"}
    family.options["sender"].assert_not_awaited()
    assert not family.state.family_care_pending(TARGET)


async def test_duty_delivers_without_second_evaluation(family, ctx, monkeypatch):
    family.add("下午去买点东西")
    cfg = family.config(works_origin="", core_db_path=family.options["core_path"])
    cfg.owner_place_key, cfg.target_place = TARGET, "console:owner"
    ctx.config.current.proactive.family_care = cfg
    ctx.config.current.schedule.items = []
    ctx.config.current.proactive.pulse.enabled = False
    ctx.config.current.proactive.idle_scheduler.enabled = False
    due = await stage(family, cfg)
    plan = family.state.family_care_plan(cfg.target_place)
    monkeypatch.setattr(ctx, "now", lambda: due)
    ctx.duty.family_care_due(AT)
    assert "family_care" not in ctx.duty.proactive_jobs
    await ctx.duty.run_once()
    await ctx.duty.proactive_jobs["family_care"]
    key = stable_key(["family_care", cfg.target_place, plan["topic_hash"], plan["message_hash"]])
    sent = ctx.store.sends.require("snd_proactive_" + key)
    assert sent.target.place == cfg.target_place and sent.content[0].text == plan["message"]
    assert family.state.family_care_plan(cfg.target_place) is None
    family.options["model_invoke"].assert_awaited_once()


@pytest.mark.parametrize("text", ["我室友刚打完球", "我还没上完普拉提", "等我打完球再说", "刚看到消息\n[引用：刚打完球]",
                                  "我想问什么时候打完球", "明天上完普拉提再去"])
async def test_not_owner_activity(family, text):
    family.add(text, account="owner-account", place="self")
    cfg = family.config(works_origin="")
    assert await run_family_care(cfg, {}, at=AT, **family.options) == {"skipped_no_context": True}


async def test_late_activity_next_morning_date_and_confirmation(family):
    late = AT.replace(hour=23)
    family.add("刚上完普拉提", account="owner-account", place="self", when=late)
    cfg = family.config(works_origin="")
    model = family.options["model_invoke"]
    model.return_value = model_output(message="小满今天上完普拉提了")
    assert await run_family_care(cfg, {}, at=late, **family.options) == {"skipped_ungrounded": True}
    model.return_value = model_output(message="小满昨晚上完普拉提啦")
    due = await stage(family, cfg, late)
    assert due.date() > late.date() and due.hour == 8
    assert await run_family_care(cfg, {}, at=due, **family.options) == {"sent": True}


async def test_model_suggested_followup_near_natural_node(family):
    family.add("我周五坐火车", account="dad")
    cfg = family.config(works_origin="", member_names={"dad": "爸爸"})
    model = family.options["model_invoke"]
    model.return_value = model_output(message="妈妈，周五火车几点呀？")
    assert await run_family_care(cfg, {}, at=AT, **family.options) == {"skipped_ungrounded": True}
    suggested = AT.replace(hour=16, minute=15)
    model.return_value = model_output(message="爸爸，周五火车几点呀？", deliver_at=suggested.isoformat())
    due = await stage(family, cfg)
    assert abs(due - suggested) <= timedelta(minutes=4)


async def test_recheck_weather_before_sending(family):
    cfg = family.config(works_origin="", member_cities={"妈妈": "武汉"}, weather_url="https://example.org/weather")
    family.options["model_invoke"].return_value = model_output("降雨", "妈妈，明天武汉下雨记得带伞。")
    forecast = {"summary": "明天下雨"}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=forecast))
    due = await stage(family, cfg, AT.replace(hour=18), weather_transport=transport)
    forecast["summary"] = "明天晴"
    result = await run_family_care(cfg, {}, at=due, weather_transport=transport, **family.options)
    assert result == {"cancelled": "resolved_or_changed"}
    family.options["sender"].assert_not_awaited()


async def test_activity_retracted_before_delivery(family):
    event = dict(id="class", title="普拉提", date="2026-11-24", time="11:30", end="12:30")
    cfg = family.config()
    family.options["model_invoke"].return_value = model_output("运动", "小满去上普拉提啦。")
    due = await stage(family, cfg, works=calendar([event]))
    result = await run_family_care(cfg, {}, at=due, works=calendar([dict(event, skip=True)]), **family.options)
    assert result == {"cancelled": "resolved_or_changed"}
    family.options["sender"].assert_not_awaited()


async def test_chat_during_delivery_recheck(family):
    family.add("周末去买点东西")
    cfg = family.config(works_origin="")
    due = await stage(family, cfg)
    family.add("今天吃什么", when=due + timedelta(seconds=1))
    result = await run_family_care(cfg, {}, at=due, clock=lambda: due + timedelta(seconds=2), **family.options)
    assert result["deferred"]
    family.options["sender"].assert_not_awaited()


async def test_return_flight_title_overrides_departure_airport(family):
    events = [trip()[0], dict(id="return", date="2026-11-23", time="15:00", end="17:30",
                              title="从西安飞返上海", location="西安咸阳国际机场"),
              dict(id="class", date="2026-11-24", time="11:30", end="12:30", title="普拉提")]
    cfg = family.config(member_cities={"主人": "上海"})
    family.options["model_invoke"].return_value = model_output(message="小满上完普拉提了")
    await stage(family, cfg, works=calendar(events))
    assert prompt(family)["timeline"][1]["city"] == "上海"
    assert prompt(family)["candidates"][0]["fact"] == ["activity", "2026-11-24", "普拉提", "本人"]


def weather_options(family, casts):
    cfg = family.config(works_origin="", member_cities={"妈妈": "武汉"}, weather_url="https://example.org/forecast")
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"forecasts": [{"casts": casts}]}))
    family.options["model_invoke"].return_value = model_output("冷空气", "武汉降温，妈妈记得添件衣服。")
    return cfg, transport


async def test_tomorrow_weather_waits_until_evening(family):
    cfg, transport = weather_options(family, [dict(date="2026-11-24", daytemp=20),
                                               dict(date="2026-11-25", daytemp=12)])
    for hour in (10, 12, 17):
        result = await run_family_care(cfg, {}, at=AT.replace(hour=hour, minute=15),
                                       weather_transport=transport, **family.options)
        assert result == {"skipped_no_context": True}
        assert not family.state.family_care_plan(TARGET)
    family.options["model_invoke"].assert_not_awaited()
    due = await stage(family, cfg, AT.replace(hour=18), weather_transport=transport)
    assert 19 <= due.hour <= 20


async def test_distant_weather_can_be_replaced_only_by_earlier_followup(family):
    cfg, transport = weather_options(family, [dict(date="2026-11-24", daytemp=20),
                                               dict(date="2026-11-25", daytemp=12)])
    at = AT.replace(hour=20, minute=50)
    tomorrow = await stage(family, cfg, at, weather_transport=transport)
    assert tomorrow.date() > at.date()
    family.add("晚上还得开会", when=at)
    model = family.options["model_invoke"]
    model.return_value = model_output("会议", "会开得顺利吗？", deliver_at=tomorrow.replace(hour=12).isoformat())
    opts = dict(weather_transport=transport, **family.options)
    assert await run_family_care(cfg, {}, at=at + timedelta(minutes=1), **opts) == {"waiting": True}
    assert family.state.family_care_plan(TARGET)["deliver_at"] == tomorrow.isoformat()
    model.return_value = model_output("会议", "会开得顺利吗？")
    earlier = await stage(family, cfg, at + timedelta(minutes=2), weather_transport=transport)
    assert earlier < tomorrow
    assert family.state.family_care_plan(TARGET)["facts"][0][0] == "followup"


@pytest.mark.parametrize("overnight", [True, False])
async def test_weather_recheck_uses_temperature_baseline_and_tolerates_rewording(family, overnight):
    casts = [dict(date="2026-11-24", daytemp=20, dayweather="晴"),
             dict(date="2026-11-25", daytemp=12, dayweather="阴")]
    cfg, transport = weather_options(family, casts)
    at = AT.replace(hour=21 if overnight else 18)
    due = await stage(family, cfg, at, weather_transport=transport)
    assert (due.date() > at.date()) == overnight
    if overnight:
        casts.pop(0)
    casts[-1].update(daytemp=13, dayweather="多云")
    assert await run_family_care(cfg, {}, at=due, weather_transport=transport, **family.options) == {"sent": True}


async def test_weather_reversal_cancels_even_when_other_hazards_remain(family):
    casts = [dict(date="2026-11-24", daytemp=20), dict(date="2026-11-25", daytemp=12)]
    cfg, transport = weather_options(family, casts)
    due = await stage(family, cfg, AT.replace(hour=21), weather_transport=transport)
    casts.pop(0)
    casts[0].update(daytemp=26, dayweather="小雨")
    assert await run_family_care(cfg, {}, at=due, weather_transport=transport, **family.options) == {
        "cancelled": "resolved_or_changed"}


async def test_owner_confirmation_strengthens_scheduled_works_fact(family):
    cfg = family.config()
    works = calendar([dict(id="class", title="普拉提", time="11:30", end="12:30", date="2026-11-24")])
    family.options["model_invoke"].return_value = model_output(message="小满上完普拉提啦")
    due = await stage(family, cfg, works=works)
    family.add("刚上完普拉提", place="self", account="owner-account", when=AT + timedelta(minutes=5))
    assert await run_family_care(cfg, {}, at=due, works=works, **family.options) == {"sent": True}


@pytest.mark.parametrize("failure", [False, TimeoutError("timeout")])
async def test_failed_delivery_has_finite_persisted_backoff(family, failure):
    family.add("下午买东西")
    cfg = family.config(works_origin="")
    due = await stage(family, cfg)
    sender = family.options["sender"]
    sender.side_effect = [failure] * 3
    for attempt in range(1, 4):
        with pytest.raises(TimeoutError if failure else RuntimeError):
            await run_family_care(cfg, {}, at=due, delivery_only=True, **family.options)
        plan = family.state.family_care_plan(TARGET)
        if attempt == 3:
            assert plan is None
            break
        assert plan["attempts"] == attempt
        retry = datetime.fromisoformat(plan["deliver_at"])
        assert timedelta(minutes=5) <= retry - due <= timedelta(minutes=15)
        assert retry.minute not in (0, 15)
        assert await run_family_care(cfg, {}, at=due + timedelta(seconds=30),
                                     delivery_only=True, **family.options) == {"waiting": True}
        due = retry
    assert sender.await_count == 3 and not family.state.read("SELECT * FROM family_care_deliveries")


@pytest.mark.parametrize("source", ["news", "push_echo", "ordinary_reply"])
async def test_news_and_echo_do_not_answer_parent_question(family, source):
    from hypo_agent.schema import PlaceTarget, SendContent, SendRequest
    family.add("下午能去看展吗？", mentions_assistant=True)
    cfg = family.config(works_origin="")
    family.options["model_invoke"].return_value = model_output("看展", "下午看展顺利吗？")
    due = await stage(family, cfg)
    when = due - timedelta(minutes=1)
    text = "今天的展览新闻"
    if source == "news":
        item = dict(id="story", batch_id="batch", url="https://example.org/news", text=text,
                    due_at=when, expires_at=due + timedelta(hours=1))
        family.state.enqueue_radar_shares(TARGET, [item], max_pending=2, at=when)
        family.state.complete_radar_share("story", batch_id="batch", target=TARGET, url=item["url"], at=when)
    else:
        send = SendRequest(id="snd_proactive_story" if source == "push_echo" else new_id("snd"),
                           trace_id="system", from_node="core", kind="say", target=PlaceTarget(place=TARGET),
                           content=[SendContent(type="text", text=text)], content_hash="hash", status="sent")
        family.store.sends.put(send)
        family.store.db.execute("INSERT INTO meta VALUES (?,?)", ("send_time_a4:" + send.id, when.isoformat()))
    if source != "ordinary_reply":
        family.add(text, from_self=True, when=when + timedelta(seconds=3))
    result = await run_family_care(cfg, {}, at=due, **family.options)
    if source == "ordinary_reply":
        assert result == {"cancelled": "resolved_or_changed"}
    else:
        assert result["deferred"]
        retry = datetime.fromisoformat(result["deliver_at"])
        assert await run_family_care(cfg, {}, at=retry, **family.options) == {"sent": True}


@pytest.mark.parametrize("text,expected", [
    ("@Bia叽 要不这周别回来了", "北京"), ("不要回来了", "北京"), ("我不回武汉", "北京"),
    ("我没回武汉", "北京"), ("回武汉吗", "北京"), ("乐宝明天回上海", "北京"),
    ("武汉冷，我去买个菜", "北京"), ("我明天回武汉", "武汉"), ("我到了南京", "南京"),
])
def test_location_belongs_to_speaker_and_destination(family, text, expected):
    from hypo_agent.proactive.family_evidence import locations
    cfg = family.config(member_cities={"妈妈": "武汉", "本人": "上海"})
    messages = [dict(speaker="family_member", name="妈妈", at=AT.isoformat(), text="我在北京出差"),
                dict(speaker="family_member", name="妈妈", at=(AT + timedelta(minutes=1)).isoformat(), text=text)]
    assert locations(cfg, messages, [], AT + timedelta(days=1))["妈妈"] == expected


@pytest.mark.parametrize("section", ["tasks", "deadlines"])
async def test_completed_dated_items_without_end(family, section):
    rows = [dict(id="done", title="答辩通过", date="2026-11-24", done=True),
            dict(id="pending", title="普拉提", date="2026-11-24"),
            dict(id="future", title="打球", date="2026-11-25", done=True)]
    family.options["model_invoke"].return_value = model_output(message="小满答辩通过啦！")
    await stage(family, family.config(), works=calendar([], **{section: rows}))
    assert [c["fact"] for c in prompt(family)["candidates"]] == [["activity", "2026-11-24", "答辩通过", "本人"]]


async def test_only_later_discussion_suppresses_activity(family):
    family.add("有空可以打乒乓球", when=AT.replace(hour=8))
    family.add("刚打完球", place="self", account="owner-account", when=AT)
    family.options["model_invoke"].return_value = model_output(message="小满打完球啦", candidate_ids=[1])
    cfg = family.config(works_origin="")
    due = await stage(family, cfg)
    family.add("小满刚打完球啦", when=AT + timedelta(minutes=5))
    assert await run_family_care(cfg, {}, at=due, **family.options) == {"cancelled": "resolved_or_changed"}


async def test_late_received_overlap_and_deduplication(family):
    from hypo_agent.proactive.family_care import merge_messages
    family.add("要去买菜")
    cfg = family.config(works_origin="")
    due = await stage(family, cfg)
    family.add("刚到家了", when=due - timedelta(minutes=4), received=due + timedelta(seconds=1))
    result = await run_family_care(cfg, {}, at=due, clock=lambda: due + timedelta(seconds=2), **family.options)
    assert result == {"cancelled": "resolved_or_changed"}
    messages = prompt(family)["family_messages"]
    assert merge_messages(messages + messages) == messages


async def test_attachment_supplement_is_neither_reply_nor_followup(family):
    ref = family.add("@爸爸 周五几点出发？", account="mom")
    family.add("[补收附件]", account="mom", reply_to=ref, when=AT - timedelta(minutes=1))
    cfg = family.config(works_origin="", member_names={"mom": "妈妈"})
    await stage(family, cfg)
    data = prompt(family)
    assert len(data["family_messages"]) == len(data["candidates"]) == 1
    assert data["family_messages"][0]["name"] == "妈妈"
    assert data["family_messages"][0]["mentions"] == ["爸爸"]


@pytest.mark.parametrize("title", ["志成杯乒乓球赛筹备", "乒乓球办赛", "篮球赛评审"])
async def test_sports_organizing_not_participation(family, title):
    event = dict(id="cup", title=title, date="2026-11-24", time="10:00", end="11:00", done=True)
    result = await run_family_care(family.config(), {}, at=AT, works=calendar([event], [event]), **family.options)
    assert result == {"skipped_no_context": True}
    family.options["model_invoke"].assert_not_awaited()
