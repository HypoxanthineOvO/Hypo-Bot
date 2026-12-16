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
from hypo_agent.proactive.state import State
from hypo_agent.schema import Batch, Content, Event, Person, Place, Sender, new_id
from hypo_agent.store import Store

AT = datetime(2026, 11, 24, 12, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
TARGET = "wechat:family@chatroom"
OWNER_PLACE = "wechat_owner:family@chatroom"


def model_output(topic="打球-11月24日", message="小满今天去打球了，挺开心。你们昨天买东西顺利吗？", **kwargs):
    return LlmResponse(json.dumps({"should_send": True, "topic_key": topic, "message": message,
                                  "mention_owner": False, "reason": "", **kwargs}, ensure_ascii=False), "family", "test")


@pytest.fixture
def family(tmp_path):
    path = tmp_path / "core"
    store = Store(path)
    store.persons.put(Person(id="owner", name="小满", is_owner=True,
                             accounts=[{"channel_id": "wechat", "account": "owner-account"}]))

    def add(text, *, channel="wechat", place="family@chatroom", account="parent", from_self=False,
            seen_from="assistant", when=AT - timedelta(minutes=30), batch_only=False, received=None):
        batch = Batch(id=new_id("bat"), place_key=f"{channel}:{place}", event_ids=[], opened_at=when, status="closed")
        event_id = new_id("evt")
        batch.event_ids.append(event_id)
        store.batches.put(batch)
        store.events.put(Event(id=event_id, kind="message", dedup_key=event_id, occurred_at=when,
                               received_at=received or when, channel_id=None if batch_only else channel,
                               seen_from=seen_from, from_self=from_self, bat_id=batch.id,
                               place=None if batch_only else Place(id=place, kind="group", title="测试群名称"),
                               sender=Sender(account=account, display_name="测试昵称"),
                               content=[Content(type="text", text=text)]))

    def config(**kwargs):
        return FamilyCareConfig(enabled=True, model="test/family", owner_mention_name="林小满",
                                target_place=TARGET, owner_place_key=OWNER_PLACE,
                                state_db_path=str(tmp_path / "state.db"), **kwargs)

    options = {"core_path": path / "core.db", "model_invoke": AsyncMock(return_value=model_output()),
               "sender": AsyncMock(return_value=True)}
    yield SimpleNamespace(add=add, config=config, options=options, state=State(tmp_path / "state.db"))
    store.close()


async def test_shares_positive_updates_and_family_hooks_with_rate_limits(family):
    ref = new_id("evt")
    family.add("刚打完球，今天手感很好", place="other-group@chatroom", account="owner-account")
    family.add("讨论顺利，今天有些进展", channel="wechat_owner", place="self",
               from_self=True, seen_from="owner")
    family.add("明天打算去打球", place="other-group@chatroom", account="owner-account")
    family.add("凌晨做完了一项工作，但还是焦虑", place="other-group@chatroom", account="owner-account")
    family.add("我们约了周末去买东西", channel="wechat_owner", seen_from="owner", batch_only=True)
    family.add("我们昨天买了点东西")
    family.add("我们昨天买了点东西", channel="wechat_owner", seen_from="owner")
    family.add("昨天已经说过跑步的事啦", from_self=True)
    family.add("旧内容不能用", when=AT - timedelta(hours=50))
    family.add("回填太晚的内容", received=AT + timedelta(hours=1))
    family.add("别人群里的聊天不能用", place="unrelated@chatroom")

    def works_response(request):
        assert (request.method, request.url.path) == ("GET", "/api/state")
        return httpx.Response(200, json={"data": {"schemaVersion": 1, "projects": [], "deadlines": [], "events": [],
            "tasks": [
                {"id": "example", "date": "2026-11-24", "title": "完成展示准备", "done": True, "notes": "内部备注"},
                {"id": "future", "date": "2026-11-27", "title": "将来的时间", "done": True},
                {"id": "past", "date": "2026-11-21", "title": "太早的任务", "done": True},
                {"id": "error", "date": "2026-11-24", "title": "检查凌晨报错", "done": True},
                {"id": "pending", "date": "2026-11-24", "title": "未完成的任务"},
            ]}})

    options = {**family.options, "works": Works(Settings(), transport=httpx.MockTransport(works_response))}
    model, sender = options["model_invoke"], options["sender"]
    model.return_value = model_output(message=f"小满打球回来了。你们昨天买东西顺利吗？ {ref}", mention_owner=True)
    cfg = family.config()
    assert await run_family_care(cfg, {}, at=AT, **options) == {"sent": True}
    assert sender.await_args.args[:3] == ("wechat", "family@chatroom", "@林小满 小满打球回来了。你们昨天买东西顺利吗？")
    args = model.await_args
    assert args.args[0] == cfg.model and args.kwargs == {"json_mode": True}
    data = json.loads(args.args[3])
    assert {row["text"] for row in data["owner_activities"]} == {
        "刚打完球，今天手感很好", "讨论顺利，今天有些进展", "凌晨做完了一项工作，但还是焦虑",
    }
    assert {(row["speaker"], row["text"]) for row in data["family_messages"]} == {
        ("family_member", "我们约了周末去买东西"), ("family_member", "我们昨天买了点东西"),
        ("assistant", "昨天已经说过跑步的事啦"),
    }
    assert len(data["family_messages"]) == 3
    assert data["works_completed"] == [
        {"date": "2026-11-24", "title": "完成展示准备"},
        {"date": "2026-11-24", "title": "检查凌晨报错"},
    ]
    assert data["weather"] is None
    assert cfg.owner_place_key not in args.args[3] and "测试昵称" not in args.args[3]

    assert await run_family_care(cfg, {}, at=AT + timedelta(hours=5), **options) == {"skipped_min_interval": True}
    model.assert_awaited_once()
    assert await run_family_care(cfg, {}, at=AT + timedelta(hours=6), **options) == {"skipped_duplicate": True}
    model.return_value = model_output("展示-11月24日", "小满今天把展示准备做完了。")
    assert await run_family_care(cfg, {}, at=AT + timedelta(hours=6), **options) == {"sent": True}
    assert await run_family_care(cfg, {}, at=AT + timedelta(hours=11), **options) == {"skipped_daily_cap": True}
    assert await run_family_care(cfg, {}, at=AT + timedelta(hours=12), **options) == {"skipped_duplicate": True}
    model.return_value = model_output("另起的键", "小满今天把展示准备做完了！")
    assert await run_family_care(cfg, {}, at=AT + timedelta(hours=12), **options) == {"skipped_duplicate": True}
    assert sender.await_count == 2
    recorded = family.state.read("SELECT day, topic_hash, message_hash FROM family_care_deliveries")
    assert len(recorded) == 2 and all(row[0] == "2026-11-24" and len(row[1]) == len(row[2]) == 64 for row in recorded)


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
        return httpx.Response(200, json={"summary": "下午有阵雨"})

    cfg = family.config(works_origin="", city="上海", weather_url="https://weather.example.test/summary?units=metric")
    options = family.options
    result = await run_family_care(cfg, {}, at=AT, weather_transport=httpx.MockTransport(weather), **options)
    assert result == {"sent": True}
    prompt = json.loads(options["model_invoke"].await_args.args[3])
    assert prompt["weather"] == (None if failure else "下午有阵雨")


async def test_dry_run_and_unconfirmed_delivery_retry_same_draft(family):
    family.add("我们下午出去买点东西")
    cfg = family.config(works_origin="")
    options = family.options
    sender, model = options["sender"], options["model_invoke"]
    assert await run_family_care(cfg, {}, at=AT, dry_run=True, **options) == {"dry_run": True, "would_send": True}
    sender.assert_not_awaited()
    assert not family.state.path.exists()
    sender.side_effect = [False, True]
    with pytest.raises(RuntimeError, match="family_care_send_unconfirmed"):
        await run_family_care(cfg, {}, at=AT, **options)
    model.reset_mock()
    assert await run_family_care(cfg, {}, at=AT + timedelta(minutes=1), **options) == {"sent": True}
    model.assert_not_awaited()
    assert sender.await_args_list[0] == sender.await_args_list[1]
    assert family.state.family_care_pending(TARGET) is None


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
    assert await run_family_care(cfg, {}, at=AT, **family.options) == {"sent": True}
    prompt = model.await_args.args[3]
    assert "上次的故障处理完了，周末去逛逛" in prompt and "wxid_family_fixture" not in prompt
    model.return_value = model_output(topic="周末安排", message="你们买到想要的东西了吗？")
    assert await run_family_care(cfg, {}, at=AT + timedelta(hours=8), **family.options) == {"skipped_duplicate": True}
