"""没回就催计时：建立、本人回复关闭、到期发送或演习、幂等、超龄不补、开关和档位。"""
import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from hypo_agent import followup
from hypo_agent.config.models import FollowUpConfig, FollowUpTierConfig
from hypo_agent.schema import (ActionScore, AskContext, AskOwnerArgs, Content, Event, Person, PersonProfile, Place,
                               PlaceTarget, RawEvent, SendContent, Sender, SendRequest, new_id)
from hypo_agent.switchboard.mentions import mentions_owner
from hypo_agent.switchboard.state import initial_tags


@pytest.fixture(autouse=True)
def teacher_template(ctx):
    ctx.config.current.routing.followup.route_to_director = False
    ctx.config.current.routing.followup.tiers["teacher"] = FollowUpTierConfig(
        timeout_s=600, keywords=["导师", "老师"], priority=True,
    )


async def say(ctx, *, account, from_self=False, text="在吗？明天的课能改到下午吗", place="teacher-direct",
              channel="sim_wechat_owner", seen_from="owner", occurred=None, kind="direct", mention=False,
              assistant=False, mention_explicit=None, reply_to=None):
    raw = RawEvent(dedup_key=f"{channel}:{new_id('evt')}", occurred_at=occurred or ctx.now(), mentions_owner=mention,
        mentions_assistant=assistant, mentions_owner_explicit=mention_explicit,
        seen_from=seen_from, from_self=from_self, reply_to=reply_to, place=Place(id=place, kind=kind, title="和陈老师的私聊"),
        sender=Sender(account=account, display_name=account), content=[Content(type="text", text=text)])
    return (await ctx.inbox.accept(channel, [raw]))[0]


def suggest(ctx, event, suggested=True, judged=True):
    batch = ctx.store.batches.require(event.bat_id)
    batch.tags = initial_tags(ctx, event)
    batch.tags.actions = {"follow_up": ActionScore(probability=.93, threshold=.8, met=suggested, suggested=suggested)} if judged else {}
    ctx.store.batches.put(batch)
    events = [ctx.store.events.require(id) for id in batch.event_ids]
    return followup.consider(ctx, batch, events, ctx.config.current)


def later(ctx, seconds):
    ctx.clock_offset_s += seconds


def home_state(ctx, transition, *, occurred=None):
    at = ctx.now()
    ctx.store.events.put(Event(id=new_id("evt"), kind="message", dedup_key=f"ops:home:{transition}:test",
        channel_id="ops", place=Place(id="home", kind="direct", title="家居"), bat_id=new_id("bat"),
        occurred_at=occurred or at, received_at=at))


@pytest.mark.parametrize("checked_while_sleeping", [True, False])
async def test_due_followup_waits_through_sleep_without_aging_out(ctx, adapter_mock, checked_while_sleeping):
    question = await say(ctx, account="teacher-wx")
    item = suggest(ctx, question)
    later(ctx, 1)
    home_state(ctx, "sleep_start")
    later(ctx, item.timeout_s + 1)
    if checked_while_sleeping:
        await followup.run(ctx)
        assert followup.get(ctx, item.bat_id).status == "waiting"
        assert not adapter_mock.sent
    later(ctx, ctx.config.current.routing.followup.stale_after_s + 1)
    home_state(ctx, "wake_up")
    await followup.run(ctx)
    await followup.run(ctx)
    assert followup.get(ctx, item.bat_id).stop_reason == "reminder_sent"
    assert len(adapter_mock.sent) == 1


async def test_owner_can_dismiss_followup_from_console_during_sleep(ctx, adapter_mock):
    question = await say(ctx, account="teacher-wx")
    item = suggest(ctx, question)
    later(ctx, 1)
    home_state(ctx, "sleep_start")
    at = ctx.now()
    ctx.store.events.put(Event(id=new_id("evt"), kind="message", dedup_key="console:dismissal",
        channel_id="console", bat_id=new_id("bat"), occurred_at=at, received_at=at,
        content=[Content(type="text", text="知道了。")]))
    later(ctx, item.timeout_s + 1)
    await followup.run(ctx)
    assert followup.get(ctx, item.bat_id).stop_reason == "owner_replied"
    assert not adapter_mock.sent


async def test_delivered_equivalent_open_ask_prevents_followup(ctx, adapter_mock):
    question = await say(ctx, account="teacher-wx")
    item = suggest(ctx, question)
    later(ctx, 1)
    await ctx.gate.ask(item.bat_id, "core", AskOwnerArgs(question="要改上课时间吗？",
        context=AskContext(who="对方", where="私聊", quote=item.question_text, guess=""),
        options=["同意", "拒绝"], urgency="now"))
    assert len(adapter_mock.sent) == 1
    later(ctx, item.timeout_s + 1)
    await followup.run(ctx)
    assert followup.get(ctx, item.bat_id).status == "cancelled"
    assert len(adapter_mock.sent) == 1


@pytest.mark.parametrize("person,place,who", [
    (" 陈老师 ", " 和陈老师的私聊 ", "陈老师"),
    ("对方", "小林", "小林"),
    ("陈老师", "课程群", "陈老师在课程群"),
    ("陈老师", "私聊", "陈老师"),
    ("", "", "对方"),
])
def test_reminder_text_uses_place_only_when_it_adds_context(person, place, who):
    item = SimpleNamespace(person_name=person, place_title=place, timeout_s=600, question_text="明天上课吗？")
    assert followup.reminder_text(item) == f"{who}等你回了 10 分钟：明天上课吗？"


@pytest.mark.asyncio
async def test_teacher_question_closes_when_owner_replies_in_time(ctx):
    question = await say(ctx, account="teacher-wx")
    item = suggest(ctx, question)
    assert item.tier == "teacher" and item.timeout_s == 600 and item.status == "waiting"
    assert item.person_name == "陈老师" and item.due_at == question.occurred_at + timedelta(minutes=10)
    later(ctx, 120)
    await say(ctx, account="owner-wx", from_self=True, text="可以")
    await followup.run(ctx)
    item = followup.get(ctx, question.bat_id)
    assert item.status == "replied" and item.stop_reason == "owner_replied"
    assert followup.view(item).reply_after_due_s < 0
    later(ctx, 3600)
    await followup.run(ctx)
    assert not ctx.store.sends.list(limit=None)


@pytest.mark.asyncio
async def test_overdue_records_dry_run_once_and_late_reply(ctx):
    ctx.config.current.gate.dry_run = True
    question = await say(ctx, account="junior-qq", channel="sim_qq", seen_from="assistant",
                         place="project-group", kind="group", text="师兄，接口文档你看了吗", mention=True)
    item = suggest(ctx, question)
    assert item.tier == "normal" and item.timeout_s == 900
    later(ctx, 899)
    await followup.run(ctx)
    assert followup.get(ctx, question.bat_id).status == "waiting"
    later(ctx, 2)
    await followup.run(ctx)
    await followup.run(ctx)
    item = followup.get(ctx, question.bat_id)
    assert item.status == "overdue" and item.stop_reason == "reminder_dry_run"
    send, = ctx.store.sends.list(limit=None)
    assert send.id == item.snd_id and send.status == "dry_run"
    assert "学弟小王" in send.content[0].text
    # 到期后本人再回：记下回复时刻和晚了多久
    later(ctx, 300)
    await say(ctx, account="owner-qq", channel="sim_qq", seen_from="assistant", place="project-group",
              kind="group", text="看了")
    await followup.run(ctx)
    item = followup.get(ctx, question.bat_id)
    view = followup.view(item)
    assert item.status == "overdue" and item.replied_at and 290 < view.reply_after_due_s < 310
    stats = followup.stats([item])
    assert stats.reminded == 1 and stats.reminded_then_replied == 1 and stats.reminded_no_reply == 0
    assert len(ctx.store.sends.list(limit=None)) == 1


@pytest.mark.asyncio
async def test_overdue_sends_one_notification_outside_dry_run(ctx, adapter_mock):
    assert ctx.config.current.gate.dry_run is False
    question = await say(ctx, account="teacher-wx")
    suggest(ctx, question)
    later(ctx, 601)
    await followup.run(ctx)
    item = followup.get(ctx, question.bat_id)
    assert item.status == "overdue" and item.stop_reason == "reminder_sent"
    send, = ctx.store.sends.list(limit=None)
    assert send.id == item.snd_id and send.status == "sent"
    await followup.run(ctx)
    assert len(adapter_mock.sent) == 1


@pytest.mark.asyncio
async def test_late_reply_keeps_pending_reminder_until_receipt(ctx, adapter_mock):
    def delayed_receipt(request):
        response = adapter_mock.handle(request)
        if "/v1/send" in request.url.path:
            raise httpx.ReadTimeout("回执暂不可查")
        return response

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(delayed_receipt))
    question = await say(ctx, account="teacher-wx")
    item = suggest(ctx, question)
    later(ctx, item.timeout_s + 1)
    await followup.run(ctx)
    assert followup.get(ctx, item.bat_id).send_status == "unknown"
    reply = await say(ctx, account="owner-wx", from_self=True, text="好的")
    await followup.run(ctx)
    assert followup.get(ctx, item.bat_id).reply_evt_id == reply.id

    await ctx.http.aclose()
    ctx.http = adapter_mock.client()
    await ctx.outbound.reconcile()
    await followup.run(ctx)
    saved = followup.get(ctx, item.bat_id)
    assert ctx.store.sends.require(saved.snd_id).status == "sent"
    assert saved.send_status == "sent" and saved.stop_reason == "reminder_sent"
    assert saved.reply_evt_id == reply.id and saved.replied_at == reply.occurred_at
    assert item.bat_id not in index_keys(ctx)
    assert sum(request.method == "POST" for request in adapter_mock.requests) == 1


@pytest.mark.asyncio
async def test_restart_long_after_due_does_not_flush_old_reminders(ctx):
    ctx.config.current.gate.dry_run = True
    question = await say(ctx, account="teacher-wx")
    suggest(ctx, question)
    later(ctx, 600 + 301)
    await followup.run(ctx)
    item = followup.get(ctx, question.bat_id)
    assert item.status == "lapsed" and item.stop_reason == "recovered_overdue"
    assert not ctx.store.sends.list(limit=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("send_status,delay,want", [
    (None, 600 + 400, ("lapsed", None)),          # 没落终态且过了 stale：停，不补演习
    (None, 600 + 30, ("overdue", "dry_run")),     # 没落终态、仍在 stale 内：只记录
    ("dry_run", 600 + 4000, ("overdue", "dry_run")),  # 已落终态：只对账
    ("blocked", 600 + 30, ("overdue", "blocked")),
])
async def test_legacy_item_with_send_id_recovers_without_submitting(ctx, send_status, delay, want):
    from hypo_agent.schema import OwnerTarget, SendContent, SendRequest
    ctx.config.current.gate.dry_run = True
    question = await say(ctx, account="teacher-wx")
    item = suggest(ctx, question)
    item.snd_id = "snd_followup_" + item.bat_id
    followup.put(ctx, item)
    if send_status:
        ctx.store.sends.put(SendRequest(id=item.snd_id, trace_id=item.bat_id, from_node="core",
            kind="notify_owner", target=OwnerTarget(owner_tier="important"),
            content=[SendContent(type="text", text="旧提醒")], content_hash="x", status=send_status))
    before = [(r.id, r.status) for r in ctx.store.sends.list(limit=None)]
    later(ctx, delay)
    await followup.run(ctx)
    item = followup.get(ctx, question.bat_id)
    assert (item.status, item.send_status) == want
    if send_status is None and want[0] == "overdue":
        assert ctx.store.sends.require(item.snd_id).status == "dry_run"
    else:
        assert [(r.id, r.status) for r in ctx.store.sends.list(limit=None)] == before


@pytest.mark.asyncio
async def test_approved_reminder_resumes_on_outbound_recovery(ctx, adapter_mock):
    from hypo_agent.schema import OwnerTarget, SendContent, SendRequest
    assert ctx.config.current.gate.dry_run is False
    request = SendRequest(id="snd_followup_bat_legacy", trace_id="bat_legacy", from_node="core",
        kind="notify_owner", target=OwnerTarget(owner_tier="important"),
        content=[SendContent(type="text", text="陈老师等你回复")], content_hash="x", status="approved")
    ctx.store.sends.put(request)
    await ctx.outbound.reconcile()
    stored = ctx.store.sends.require(request.id)
    assert stored.status == "sent"
    assert len(adapter_mock.sent) == 1


@pytest.mark.asyncio
async def test_owner_reply_found_behind_many_group_messages(ctx):
    question = await say(ctx, account="junior-qq", channel="sim_qq", seen_from="assistant",
                         place="busy-group", kind="group", text="师兄在吗", mention=True)
    item = suggest(ctx, question)
    base = question.occurred_at

    def raw(i, offset, account="visitor-qq", from_self=False):
        return RawEvent(dedup_key=f"sim_qq:noise-{i}", occurred_at=base + timedelta(seconds=offset),
            seen_from="assistant", from_self=from_self, place=Place(id="busy-group", kind="group", title="忙群"),
            sender=Sender(account=account, display_name="群友"), content=[Content(type="text", text=f"闲聊 {i}")])
    # 同一时刻的他人消息、助手回显，再加 250 条他人发言，都排在本人回复之前
    noise = [raw("same-a", 0), raw("same-b", 0), raw("echo", 0, account="assistant-qq", from_self=True)]
    noise += [raw(i, 1 + i * .01) for i in range(250)]
    await ctx.inbox.accept("sim_qq", noise)
    await followup.run(ctx)
    assert followup.get(ctx, item.bat_id).status == "waiting"
    later(ctx, 60)
    reply = await say(ctx, account="owner-qq", channel="sim_qq", seen_from="assistant", place="busy-group",
                      kind="group", text="在")
    await followup.run(ctx)
    item = followup.get(ctx, item.bat_id)
    assert item.status == "replied" and item.reply_evt_id == reply.id


@pytest.mark.asyncio
async def test_owner_reply_at_same_instant_after_question_counts(ctx):
    question = await say(ctx, account="teacher-wx")
    item = suggest(ctx, question)
    await say(ctx, account="owner-wx", from_self=True, text="好", occurred=question.occurred_at)
    await followup.run(ctx)
    assert followup.get(ctx, item.bat_id).status == "replied"


@pytest.mark.asyncio
async def test_new_question_after_owner_reply_is_not_swallowed(ctx):
    q1 = await say(ctx, account="teacher-wx")
    one = suggest(ctx, q1)
    later(ctx, 30)
    await say(ctx, account="owner-wx", from_self=True, text="可以")
    later(ctx, 30)
    q2 = await say(ctx, account="teacher-wx", text="那周四呢？")
    two = suggest(ctx, q2)  # Duty 还没跑；不能并入已被回复的旧条
    assert two.bat_id == q2.bat_id != one.bat_id
    assert followup.get(ctx, q1.bat_id).status == "replied"
    await followup.run(ctx)
    assert followup.get(ctx, q2.bat_id).status == "waiting"


@pytest.mark.asyncio
async def test_backfill_question_already_overdue_only_recorded(ctx):
    ctx.config.current.gate.dry_run = True
    question = await say(ctx, account="teacher-wx", occurred=ctx.now() - timedelta(minutes=40))
    item = suggest(ctx, question)
    assert item.backfill
    await followup.run(ctx)
    item = followup.get(ctx, question.bat_id)
    assert item.status == "lapsed" and item.stop_reason == "backfill_overdue"
    assert not ctx.store.sends.list(limit=None)


@pytest.mark.asyncio
async def test_owner_only_batch_and_unsuggested_are_skipped(ctx):
    mine = await say(ctx, account="owner-wx", from_self=True, text="你明天有空吗")
    assert suggest(ctx, mine) is None
    other = await say(ctx, account="teacher-wx")
    assert suggest(ctx, other, suggested=False) is None
    assert followup.all_items(ctx) == []


@pytest.mark.parametrize('text,adapter_match,prose_match', [
    ('@SampleOwner的小助理 你有多大的权限啊', False, False),
    ('请问@SampleOwner的小助理\u2005你有多大的权限啊', True, False),
    ('hello@SampleOwner的小助理 OWNER@example.com', False, False),
    ('@SampleOwner的小助理 SampleOwner老板你在吗', True, True),
])
async def test_assistant_group_mention_does_not_start_owner_followup(ctx, text, adapter_match, prose_match):
    owner = ctx.owner()
    owner.profile = PersonProfile(aliases=['SampleOwner'])
    ctx.store.persons.put(owner)
    question = await say(ctx, account='junior-qq', channel='sim_qq', seen_from='assistant',
                         place='project-group', kind='group', text=text, assistant=True,
                         mention=adapter_match, mention_explicit=False if adapter_match else None)
    assert mentions_owner(question, ctx) is prose_match
    assert suggest(ctx, question) is None
    assert followup.all_items(ctx) == []


@pytest.mark.parametrize('mention_explicit', (True, None), ids=('explicit', 'legacy'))
async def test_explicit_owner_mention_survives_unrelated_assistant_send(ctx, adapter_mock, mention_explicit):
    question = await say(ctx, account='junior-qq', channel='sim_qq', seen_from='assistant',
                         place='project-group', kind='group', text='@小助理 @本人 明天开会吗？',
                         assistant=True, mention=True, mention_explicit=mention_explicit)
    sent = await ctx.outbound.send(SendRequest(id=new_id('snd'), trace_id='unrelated', dlv_id='dlv_unrelated',
        from_node=ctx.nodes.director().id, kind='say', target=PlaceTarget(place='sim_qq:project-group'),
        content=[SendContent(type='text', text='另一件事已办好')], content_hash='unrelated', status='approved'))
    assert sent.status == 'sent'
    assert mentions_owner(question, ctx)
    item = suggest(ctx, question)
    assert item.status == 'waiting'
    later(ctx, item.timeout_s + 1)
    await followup.run(ctx)
    assert followup.get(ctx, item.bat_id).stop_reason == 'reminder_sent'
    assert len(adapter_mock.sent) == 2


@pytest.mark.asyncio
async def test_group_followup_settles_when_assistant_replies_without_explicit_owner_mention(ctx, adapter_mock):
    owner = ctx.owner()
    owner.profile = PersonProfile(aliases=['SampleOwner'])
    ctx.store.persons.put(owner)
    question = await say(ctx, account='junior-qq', channel='sim_qq', seen_from='assistant',
                         place='project-group', kind='group', text='SampleOwner 帮我看看服务状态？',
                         assistant=False, mention=False, mention_explicit=False)
    item = suggest(ctx, question)
    assert item is not None and item.status == 'waiting'
    sent = await ctx.outbound.send(SendRequest(
        id=new_id('snd'), trace_id=item.bat_id, dlv_id=new_id('dlv'),
        from_node=ctx.nodes.director().id, kind='say', target=PlaceTarget(place='sim_qq:project-group'),
        content=[SendContent(type='text', text='服务运行正常。')], content_hash='assistant_reply',
        source_refs=[question.id], status='approved'))
    assert sent.status == 'sent'
    later(ctx, item.timeout_s + 1)
    await followup.run(ctx)
    settled = followup.get(ctx, item.bat_id)
    assert settled.status == 'replied' and settled.stop_reason == 'assistant_replied'
    assert len(adapter_mock.sent) == 1


@pytest.mark.asyncio
async def test_switch_off_records_nothing(ctx):
    ctx.config.current.routing.followup.enabled = False
    question = await say(ctx, account="teacher-wx")
    assert suggest(ctx, question) is None
    await followup.run(ctx)
    assert followup.all_items(ctx) == []


@pytest.mark.asyncio
async def test_same_person_waiting_is_merged_not_doubled(ctx):
    first = await say(ctx, account="teacher-wx")
    one = suggest(ctx, first)
    later(ctx, 30)
    second = await say(ctx, account="teacher-wx", text="收到请回复")
    merged = suggest(ctx, second)
    assert merged.bat_id == one.bat_id and second.bat_id in merged.related_bat_ids
    assert suggest(ctx, second).bat_id == one.bat_id
    assert len(followup.all_items(ctx)) == 1


def test_config_caps_at_thirty_minutes():
    cfg = FollowUpConfig()
    assert (cfg.enabled, cfg.general_s, cfg.teacher_s, cfg.lenient_teacher_s) == (True, 900, 600, 1800)
    for field in ("general_s", "teacher_s", "lenient_teacher_s"):
        with pytest.raises(ValidationError):
            FollowUpConfig(**{field: 1801})
        with pytest.raises(ValidationError):
            FollowUpConfig(**{field: 0})
    assert FollowUpConfig(teacher_s=1800).teacher_s == 1800


def profiled(name="赵五", note="同学", **profile):
    return SimpleNamespace(name=name, note=note, profile=SimpleNamespace(**profile))


def test_tier_order_profile_tier_then_is_teacher_then_fallback():
    cfg = FollowUpConfig(default_tier="general", tiers={"teacher": {
        "timeout_s": 600, "priority": True, "keywords": ["导师", "老师"],
    }})
    assert followup.tier_of(Person(id="ps_x", name="张三", note="同学"), cfg) == ("general", 900)
    assert followup.tier_of(None, cfg) == ("general", 900)
    assert followup.tier_of(Person(id="ps_y", name="李四", note="课程导师；微信 x"), cfg) == ("teacher", 600)
    assert followup.tier_of(Person(id="ps_z", name="王老师"), cfg) == ("teacher", 600)
    assert followup.tier_of(Person(id="ps_m", name="妈妈", note="母亲"), cfg) == ("general", 900)
    # 1. profile.followup_tier 优先
    assert followup.tier_of(profiled(followup_tier="lenient_teacher", is_teacher=True), cfg) == ("lenient_teacher", 1800)
    assert followup.tier_of(profiled(name="钱老师", followup_tier="general"), cfg) == ("general", 900)
    # 2. 没有档位或档位无法识别时看 profile.is_teacher
    assert followup.tier_of(profiled(followup_tier=None, is_teacher=True), cfg) == ("teacher", 600)
    assert followup.tier_of(profiled(followup_tier="vip", is_teacher=True), cfg) == ("teacher", 600)
    assert followup.tier_of(profiled(name="钱老师", note="老师", is_teacher=False), cfg) == ("general", 900)
    # 3. 都没有再走备注/称呼兜底
    assert followup.tier_of(profiled(name="孙老师", note="", is_teacher=None), cfg) == ("teacher", 600)
    custom = FollowUpConfig(lenient_teacher_s=1200)
    assert followup.tier_of(profiled(followup_tier="lenient_teacher"), custom) == ("lenient_teacher", 1200)


@pytest.mark.asyncio
async def test_folded_place_gets_no_candidate(ctx, monkeypatch):
    real_get = ctx.store.places.get

    def folded(key):
        place = real_get(key)
        return place.model_copy(update={"attention": "folded"}) if place else place
    question = await say(ctx, account="teacher-wx")
    monkeypatch.setattr(ctx.store.places, "get", folded)
    assert suggest(ctx, question) is None
    assert followup.all_items(ctx) == []


@pytest.mark.asyncio
async def test_pipeline_creates_candidate_from_judge_suggestion(ctx, monkeypatch):
    from hypo_agent.judge.tests.probabilities import answer
    from hypo_agent.switchboard.tests.helpers import accept, mock_effects, pump
    mock_effects(ctx)
    cfg = ctx.config.current.judges
    cfg.implementation, cfg.model, cfg.api_key_env = "decisions", "test-model", "TEST_FOLLOWUP_KEY"
    cfg.endpoint, cfg.action_judging = "https://decisions.invalid/v1/decisions", True
    cfg.action_thresholds = {"follow_up": .8}
    monkeypatch.setenv(cfg.api_key_env, "fixture-only")

    def respond(request):
        body = json.loads(request.content)
        choices = {"matter": "question", "about_owner": "是", "urgent": "否", "needs_action": "否"}
        scores = [answer(q["name"], [c["value"] for c in q["choices"]],
                         choices.get(q["name"], "是" if q["name"] == "follow_up" else "否"), .9)
                  for q in body["questions"]]
        return httpx.Response(200, json={"model": "test-model", "answers": scores})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        ctx.judge.decisions.http = http
        batch = await pump(ctx, await accept(ctx, text=f"{ctx.owner().name}，周五能交吗？"))
    item = followup.get(ctx, batch.id)
    assert item and item.person_name == "学弟小王" and item.status == "waiting"
    logs = [j for j in ctx.store.journal.list(trace_id=batch.id, module="G1", limit=None)]
    assert logs and logs[0].detail["kind"] == "follow_up"


@pytest.mark.asyncio
async def test_console_lists_followups(ctx):
    from hypo_agent.console import Console  # noqa: F401 - 确认入口已注册
    ctx.config.current.gate.dry_run = True
    question = await say(ctx, account="teacher-wx")
    suggest(ctx, question)
    later(ctx, 601)
    await followup.run(ctx)
    result = followup.response(ctx)
    assert result.enabled and result.dry_run
    assert result.stats.reminded == 1 and result.stats.by_tier == {"teacher": 1}
    assert result.stats.reminded_by_tier == {"teacher": 1}
    assert result.items[0].person_name == "陈老师" and result.items[0].send_status == "dry_run"


@pytest.mark.asyncio
async def test_console_http_endpoint(ctx):
    from fastapi import FastAPI
    from hypo_agent.core.app import install_errors
    question = await say(ctx, account="teacher-wx")
    suggest(ctx, question)
    app = FastAPI()
    install_errors(app)
    ctx.console.register(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
            headers={"Authorization": f"Bearer {ctx.config.current.runtime.console_token}"}) as client:
        response = await client.get("/v1/console/followups")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["stats"]["waiting"] == 1 and body["items"][0]["tier"] == "teacher"
        assert (await client.get("/v1/console/followups", headers={"Authorization": "Bearer wrong"})).status_code == 401


@pytest.mark.asyncio
async def test_followup_report_counts_reminders(ctx):
    ctx.config.current.gate.dry_run = True
    q1 = await say(ctx, account="teacher-wx")
    suggest(ctx, q1)
    later(ctx, 601)
    await followup.run(ctx)
    later(ctx, 120)
    await say(ctx, account="owner-wx", from_self=True, text="好的")
    await followup.run(ctx)
    report = followup.response(ctx)
    assert report.stats.reminded == report.stats.reminded_then_replied == 1
    assert report.stats.reminded_by_tier == {"teacher": 1}
    assert report.stats.by_trigger == report.stats.reminded_by_trigger == {"judge": 1}
    assert list(report.stats.reminded_by_place.values()) == [1]
    item, = report.items
    assert 90 < item.reply_after_due_s < 150
    assert item.person_name == "陈老师" and item.send_status == "dry_run"


@pytest.mark.asyncio
async def test_folded_later_cancels_waiting(ctx, monkeypatch):
    question = await say(ctx, account="teacher-wx")
    suggest(ctx, question)
    place = ctx.store.places.get(question.bat_id and "sim_wechat_owner:teacher-direct")
    place.attention = "folded"
    ctx.store.places.put(place)
    await followup.run(ctx)
    item = followup.get(ctx, question.bat_id)
    assert item.status == "cancelled" and item.stop_reason == "folded"
    assert followup.stats([item]).cancelled == 1


@pytest.mark.asyncio
async def test_scan_skips_old_closed_items(ctx):
    question = await say(ctx, account="teacher-wx")
    item = suggest(ctx, question)
    item.status, item.stop_reason = "replied", "owner_replied"
    followup.put(ctx, item)
    assert followup.active_items(ctx, ctx.now()) == []
    item.status = "overdue"
    followup.put(ctx, item)
    assert [i.bat_id for i in followup.active_items(ctx, ctx.now())] == [item.bat_id]
    assert followup.active_items(ctx, ctx.now() + timedelta(days=2)) == []


def group_place(monkeypatch, ctx, **fields):
    real_get = getattr(ctx.store.places.get, "original", ctx.store.places.get)

    def get(key):
        place = real_get(key)
        if place is None or "lab" not in key:
            return place
        data = {**place.model_dump(), **fields}
        return SimpleNamespace(**data)
    get.original = real_get
    monkeypatch.setattr(ctx.store.places, "get", get)


async def ask_in_group(ctx, account="junior-qq", text="@本人 这个能看下吗", mention=True, place="lab"):
    channel = "sim_wechat_owner" if account == "teacher-wx" else "sim_qq"
    seen = "owner" if channel == "sim_wechat_owner" else "assistant"
    return await say(ctx, account=account, channel=channel, seen_from=seen, place=place, kind="group",
                     text=text, mention=mention)


@pytest.mark.asyncio
@pytest.mark.parametrize("fields,account,want", [
    ({"mention_followup_tier": "lenient_teacher"}, "junior-qq", ("lenient_teacher", 1800)),
    ({"mention_followup_tier": "lenient_teacher"}, "teacher-wx", ("teacher", 600)),   # 本人档位更短
    ({"mention_followup_tier": "teacher"}, "junior-qq", ("teacher", 600)),
    ({"attention": "active"}, "junior-qq", ("normal", 900)),
    ({"attention": "active", "mention_followup_tier": None}, "teacher-wx", ("teacher", 600)),
])
async def test_mention_creates_candidate_with_place_tier(ctx, monkeypatch, fields, account, want):
    question = await ask_in_group(ctx, account=account)
    group_place(monkeypatch, ctx, **fields)
    item = suggest(ctx, question, judged=False)
    assert item and item.triggers == ["mention"] and (item.tier, item.timeout_s) == want
    assert item.question_evt_id == question.id and item.probability == 1


@pytest.mark.asyncio
async def test_mention_without_place_tier_keeps_old_behaviour(ctx, monkeypatch):
    question = await ask_in_group(ctx)
    group_place(monkeypatch, ctx, attention="normal")
    assert suggest(ctx, question, judged=False) is None
    plain = await ask_in_group(ctx, text="随便聊聊", mention=False, place="lab2")
    group_place(monkeypatch, ctx, attention="active")
    assert suggest(ctx, plain, judged=False) is None
    assert followup.all_items(ctx) == []


async def test_judge_suggestion_cannot_treat_generic_group_chatter_as_waiting_for_owner(ctx):
    question = await ask_in_group(ctx, text="大家看过今天的消息吗？", mention=False)
    assert suggest(ctx, question) is None
    addressed = await ask_in_group(ctx, text="请你确认一下时间", mention=True, place="other-lab")
    assert suggest(ctx, addressed).question_evt_id == addressed.id


@pytest.mark.asyncio
async def test_judge_and_mention_merge_into_one(ctx, monkeypatch):
    question = await ask_in_group(ctx)
    group_place(monkeypatch, ctx, mention_followup_tier="lenient_teacher")
    item = suggest(ctx, question)
    # 判断器给一般人 15 分钟，场所给 30 分钟，取更短
    assert item.triggers == ["judge", "mention"] and item.tier == "normal"
    later(ctx, 20)
    second = await ask_in_group(ctx, text="还在吗", mention=True)
    merged = suggest(ctx, second)
    assert merged.bat_id == item.bat_id and second.bat_id in merged.related_bat_ids
    assert suggest(ctx, second).bat_id == item.bat_id
    assert len(followup.all_items(ctx)) == 1
    stats = followup.stats(followup.all_items(ctx))
    assert stats.by_trigger == {"judge": 1, "mention": 1} and list(stats.by_place.values()) == [1]


@pytest.mark.asyncio
async def test_mention_only_batch_merges_with_later_judged(ctx, monkeypatch):
    first = await ask_in_group(ctx)
    group_place(monkeypatch, ctx, attention="active")
    one = suggest(ctx, first, judged=False)
    later(ctx, 20)
    second = await ask_in_group(ctx, text="周五前要", mention=True)
    merged = suggest(ctx, second)
    assert merged.bat_id == one.bat_id and merged.triggers == ["judge", "mention"]


@pytest.mark.asyncio
async def test_mention_reminder_records_and_stats_by_trigger(ctx, monkeypatch):
    ctx.config.current.gate.dry_run = True
    question = await ask_in_group(ctx)
    group_place(monkeypatch, ctx, attention="active")
    suggest(ctx, question, judged=False)
    later(ctx, 901)
    await followup.run(ctx)
    result = followup.response(ctx)
    assert result.stats.reminded_by_trigger == {"mention": 1}
    assert result.stats.reminded_by_tier == {"normal": 1}
    assert ctx.store.sends.require(result.items[0].snd_id).status == "dry_run"


def index_keys(ctx):
    return {k: s for k, s in ctx.store.db.execute("SELECT key, status FROM followup_index")}


@pytest.mark.asyncio
async def test_index_holds_only_live_candidates_and_drops_settled(ctx):
    question = await say(ctx, account="teacher-wx")
    item = suggest(ctx, question)
    assert index_keys(ctx) == {item.bat_id: "waiting"}
    plan = ctx.store.db.execute("EXPLAIN QUERY PLAN SELECT key FROM followup_index WHERE status='waiting' AND place_key=?",
                                ("x",)).fetchall()
    assert any("ix_followup_index" in str(row) for row in plan)
    later(ctx, item.timeout_s + 1)
    await followup.run(ctx)
    assert index_keys(ctx) == {item.bat_id: "overdue"}
    # 到期 24 小时后还没回复：移出索引，计时检查不再查它；meta 里的记录保留。
    later(ctx, 24 * 3600 + 1)
    await followup.run(ctx)
    assert index_keys(ctx) == {} and followup.get(ctx, item.bat_id).status == "overdue"
    other = await say(ctx, account="teacher-wx", place="other-direct", text="另一个问题")
    second = suggest(ctx, other)
    assert second.bat_id in index_keys(ctx)
    await say(ctx, account="owner-wx", from_self=True, place="other-direct", text="好的")
    await followup.run(ctx)
    assert second.bat_id not in index_keys(ctx) and followup.get(ctx, second.bat_id).status == "replied"


@pytest.mark.asyncio
async def test_upgrade_backfills_index_from_meta(ctx, tmp_path):
    from contextlib import closing
    from hypo_agent.store import Store
    question = await say(ctx, account="teacher-wx")
    item = suggest(ctx, question)
    done = item.model_copy(update={"bat_id": "bat_done", "id": "fu_bat_done", "status": "replied"})
    with closing(Store(tmp_path / "old")) as store:
        # 模拟升级前的库：只有 meta，没有索引，版本仍是 1。
        store.db.execute("INSERT INTO meta VALUES(?,?)", ("followup:" + item.bat_id, item.model_dump_json()))
        store.db.execute("INSERT INTO meta VALUES(?,?)", ("followup:bat_done", done.model_dump_json()))
        store.db.execute("DELETE FROM followup_index")
        store.db.execute("DELETE FROM schema_version WHERE version > 1")
    with closing(Store(tmp_path / "old")) as store:
        assert {k for k, in store.db.execute("SELECT key FROM followup_index")} == {item.bat_id}
        assert store.db.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 2


def test_custom_tier_accepts_profile_value_keyword_and_default():
    from hypo_agent.schema import PersonProfile

    cfg = FollowUpConfig(tiers={"on_call": {"timeout_s": 180, "keywords": ["ON CALL"], "priority": True}},
                         default_tier="low")
    explicit = Person(id="p1", name="A", profile=PersonProfile(followup_tier="on_call"))
    inferred = Person(id="p2", name="B", profile=PersonProfile(role="on call engineer"))
    assert followup.tier_of(explicit, cfg) == followup.tier_of(inferred, cfg) == ("on_call", 180)
    assert followup.tier_of(None, cfg) == ("low", 1800)
    assert followup.tier_of(None, FollowUpConfig(general_s=500)) == ("general", 500)


async def test_paired_owner_reply_closes_followup_and_stale_sends(ctx, adapter_mock):
    from hypo_agent.inbox.paired_places import save_paired_places
    from hypo_agent.schema import Delivery, ToolInvocation

    assistant, mirror = "sim_wechat:home@chatroom", "sim_wechat_owner:home@chatroom"
    save_paired_places(ctx.store, assistant, mirror)
    ctx.config.current.gate.enforce_label_levels = False
    question = await say(ctx, account="fixture-parent", channel="sim_wechat", seen_from="assistant",
                         place="home@chatroom", kind="group", text="建议周五一起吃饭，你看怎么样？", mention=True)
    item = suggest(ctx, question)
    assert item is not None and item.status == "waiting"
    node = ctx.nodes.director()
    delivery = Delivery(id=new_id("dlv"), trace_id=question.bat_id, node_id=node.id, events=[question],
                        expect="reply", reply_place=assistant, status="submitted")
    ctx.store.deliveries.put(delivery)
    ask = await ctx.gate.ask(question.bat_id, node.id, AskOwnerArgs(question="要我帮你回复吗？",
        context=AskContext(who="家人", where="群聊", quote="建议一起吃饭", guess="先确认时间"),
        options=["同意", "拒绝"]), notify=False)

    later(ctx, 1)
    mirrored = await say(ctx, account="fixture-parent", place="home@chatroom", kind="group",
                         text="建议周五一起吃饭，你看怎么样？", mention=True)
    unrelated = await say(ctx, account="fixture-peer", place="home@chatroom", kind="group",
                          text="想确认另一件事")
    later(ctx, 1)
    await say(ctx, account="fixture-owner", from_self=True, place="home@chatroom", kind="group",
              reply_to=unrelated.id, text="另一件事已经好了")
    assert followup.first_reply(ctx, item) is None
    later(ctx, 1)
    reply = await say(ctx, account="fixture-owner", from_self=True, place="home@chatroom", kind="group",
                      reply_to=mirrored.dedup_key, text="周五可以")

    for call_id, target, kind in (("obsolete-group", {"place": assistant}, "say"),
                                  ("obsolete-owner", {"owner_tier": "important"}, "notify_owner")):
        result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id=call_id,
            name="outbox.send", arguments={"target": target, "kind": kind,
                                           "content": [{"type": "text", "text": "周五吃饭"}]}))
        assert (result["status"], result["reason"]) == ("blocked", "owner_already_replied")
    await ctx.gate.send_ask_notice(ask.id)
    assert ctx.store.asks.require(ask.id).status == "expired"
    later(ctx, item.timeout_s + 1)
    await followup.run(ctx)
    saved = followup.get(ctx, item.bat_id)
    assert saved.status == "replied" and saved.reply_evt_id == reply.id
    assert not adapter_mock.sent
    skipped = ctx.store.journal.list(trace_id=question.bat_id, outcome="skipped")
    assert any(entry.detail.get("reason") == "owner_already_replied" for entry in skipped)


async def test_group_reply_does_not_close_same_senders_other_topic(ctx):
    first = await say(ctx, account="fixture-parent", place="room", kind="group",
                      text="周五要一起吃饭吗？", mention=True)
    first_item = suggest(ctx, first)
    later(ctx, 20)
    second = await say(ctx, account="fixture-parent", place="room", kind="group",
                       text="周六怎么去车站？", mention=True)
    second_item = suggest(ctx, second)
    assert second_item.bat_id != first_item.bat_id
    later(ctx, 1)
    reply = await say(ctx, account="fixture-owner", from_self=True, place="room", kind="group",
                      text="可以坐公交", reply_to=second.id)
    await followup.run(ctx)
    assert followup.get(ctx, first_item.bat_id).status == "waiting"
    assert followup.get(ctx, second_item.bat_id).reply_evt_id == reply.id


@pytest.mark.parametrize(("mention_view", "quotes_question", "cancelled"), [
    (None, False, True),
    ("owner", True, True),
    ("owner", False, False),
    ("assistant", False, False),
])
async def test_owner_message_while_adapter_is_being_checked(
        ctx, adapter_mock, monkeypatch, mention_view, quotes_question, cancelled):
    import asyncio

    from hypo_agent.inbox.paired_places import save_paired_places
    from hypo_agent.schema import Delivery, ToolInvocation

    assistant, mirror = "sim_wechat:queue@chatroom", "sim_wechat_owner:queue@chatroom"
    save_paired_places(ctx.store, assistant, mirror)
    ctx.config.current.gate.enforce_label_levels = False
    question = await say(ctx, account="fixture-parent", channel="sim_wechat", seen_from="assistant",
                         place="queue@chatroom", kind="group", text="明天几点开会？")
    node = ctx.nodes.director()
    delivery = Delivery(id=new_id("dlv"), trace_id=question.bat_id, node_id=node.id, events=[question],
                        expect="reply", reply_place=assistant, status="submitted")
    ctx.store.deliveries.put(delivery)
    checking, proceed = asyncio.Event(), asyncio.Event()
    check = ctx.outbound.check

    async def check_with_pause(*args, **kwargs):
        checking.set()
        await proceed.wait()
        return await check(*args, **kwargs)

    monkeypatch.setattr(ctx.outbound, "check", check_with_pause)
    send = asyncio.create_task(ctx.tools.invoke(node.id, ToolInvocation(
        dlv_id=delivery.id, tool_call_id="awaiting-capabilities", name="outbox.send",
        arguments={"target": {"place": assistant}, "content": [{"type": "text", "text": "明天下午两点"}]})))
    try:
        await asyncio.wait_for(checking.wait(), 1)
        later(ctx, 1)
        text = "明天下午三点" if cancelled else "明天天气怎么样"
        owner_message = await say(ctx, account="fixture-owner", from_self=True, place="queue@chatroom", kind="group",
                                  assistant=mention_view == "owner", reply_to=question.id if quotes_question else None,
                                  text=f"@助手 {text}" if mention_view == "owner" else text)
        if mention_view == "assistant":
            await say(ctx, account="fixture-owner", channel="sim_wechat", seen_from="assistant",
                      place="queue@chatroom", kind="group", assistant=True,
                      text=f"@助手 {text}", occurred=owner_message.occurred_at)
        proceed.set()
        result = await asyncio.wait_for(send, 1)
        if cancelled:
            assert result["status"] == "blocked" and result["reason"] == "owner_already_replied"
            assert not adapter_mock.sent
        else:
            assert result["status"] == "sent"
            (body, _), = adapter_mock.sent.values()
            assert body.content[0].text == "明天下午两点"
    finally:
        if not send.done():
            send.cancel()
            await asyncio.gather(send, return_exceptions=True)


async def test_due_followup_routes_to_director_with_recent_messages(ctx, adapter_mock, monkeypatch):
    ctx.config.current.routing.followup.route_to_director = True
    delivered = []

    async def fake_deliver(note):
        note.status = "queued"
        ctx.store.deliveries.put(note)
        delivered.append(note)
        return note

    monkeypatch.setattr(ctx.runtime, "deliver", fake_deliver)
    question = await say(ctx, account="peer-wx", text="之前配代理什么", place="peer-direct")
    item = suggest(ctx, question)
    later(ctx, 11)
    await say(ctx, account="peer-wx", text="配一半ds不干了", place="peer-direct")
    later(ctx, 6)
    await say(ctx, account="peer-wx", text="就切glm", place="peer-direct")

    later(ctx, item.timeout_s + 1)
    await followup.run(ctx)
    assert not adapter_mock.sent
    assert len(delivered) == 1
    note = delivered[0]
    assert note.expect == "note"
    assert note.node_id == ctx.nodes.director().id
    assert note.facts["type"] == "followup_due"
    recent_texts = [m["text"] for m in note.facts["recent_messages"]]
    assert "之前配代理什么" in recent_texts
    assert "配一半ds不干了" in recent_texts
    assert "就切glm" in recent_texts

    # 主任处理中，再次 tick 不会重复派送也不会兜底硬发
    await followup.run(ctx)
    assert len(delivered) == 1
    assert not adapter_mock.sent

    # 主任完成研判（即使选择静默不催），followup 正常收口
    note.status = "finished"
    ctx.store.deliveries.put(note)
    await followup.run(ctx)
    done = followup.get(ctx, item.bat_id)
    assert done.status == "overdue" and done.stop_reason == "director_notified"
    assert not adapter_mock.sent


async def test_due_followup_falls_back_to_core_when_director_delivery_fails(ctx, adapter_mock, monkeypatch):
    ctx.config.current.routing.followup.route_to_director = True

    async def fake_deliver(note):
        note.status = "failed"
        ctx.store.deliveries.put(note)
        return note

    monkeypatch.setattr(ctx.runtime, "deliver", fake_deliver)
    question = await say(ctx, account="peer-wx", text="明天的会还开吗？", place="peer-direct")
    item = suggest(ctx, question)
    later(ctx, item.timeout_s + 1)
    await followup.run(ctx)
    assert not adapter_mock.sent
    failed = ctx.store.deliveries.require(followup.get(ctx, item.bat_id).dlv_id)
    await ctx.runtime._notify(failed)
    assert not adapter_mock.sent
    # 下一轮检测到主任派送明确失败，自动走核心兜底
    await followup.run(ctx)
    done = followup.get(ctx, item.bat_id)
    assert done.status == "overdue" and done.stop_reason == "reminder_sent"
    assert len(adapter_mock.sent) == 1


async def test_due_followup_falls_back_to_core_when_director_times_out(ctx, adapter_mock, monkeypatch):
    ctx.config.current.routing.followup.route_to_director = True
    ctx.config.current.routing.followup.director_timeout_s = 120

    async def fake_deliver(note):
        note.status = "submitted"
        note.submitted_at = ctx.now()
        ctx.store.deliveries.put(note)
        return note

    monkeypatch.setattr(ctx.runtime, "deliver", fake_deliver)
    question = await say(ctx, account="peer-wx", text="文件发我一份？", place="peer-direct")
    item = suggest(ctx, question)
    later(ctx, item.timeout_s + 1)
    await followup.run(ctx)
    assert not adapter_mock.sent
    later(ctx, 121)
    await followup.run(ctx)
    done = followup.get(ctx, item.bat_id)
    assert done.status == "overdue" and done.stop_reason == "reminder_sent"
    assert len(adapter_mock.sent) == 1


async def test_due_followup_falls_back_immediately_when_deliver_raises(ctx, adapter_mock, monkeypatch):
    ctx.config.current.routing.followup.route_to_director = True

    async def broken_deliver(note):
        raise RuntimeError("director unavailable")

    monkeypatch.setattr(ctx.runtime, "deliver", broken_deliver)
    question = await say(ctx, account="peer-wx", text="在吗？", place="peer-direct")
    item = suggest(ctx, question)
    later(ctx, item.timeout_s + 1)
    await followup.run(ctx)
    done = followup.get(ctx, item.bat_id)
    assert done.status == "overdue" and done.stop_reason == "reminder_sent"
    assert len(adapter_mock.sent) == 1


@pytest.mark.parametrize("winner", ["timeout", "director", "owner_reply", "race"])
async def test_director_and_core_share_one_followup_claim(ctx, adapter_mock, monkeypatch, winner):
    ctx.config.current.routing.followup.route_to_director = True
    ctx.config.current.gate.enforce_label_levels = False

    async def submit_delivery(note):
        note.status, note.submitted_at = "submitted", ctx.now()
        ctx.store.deliveries.put(note)
    monkeypatch.setattr(ctx.runtime, "deliver", submit_delivery)

    question = await say(ctx, account="peer-wx")
    item = suggest(ctx, question)
    later(ctx, item.timeout_s + 1)
    await followup.run(ctx)
    item = followup.get(ctx, item.bat_id)
    notice = ctx.gate.owner_request("important", "请确认对方的问题", trace_id=item.bat_id)
    notice.dlv_id, notice.from_node = item.dlv_id, ctx.nodes.director().id
    later(ctx, 181)
    if winner == "timeout":
        await followup.run(ctx)
    elif winner == "owner_reply":
        await say(ctx, account="owner", from_self=True, reply_to=question.id)

    if winner == "race":
        barrier = asyncio.Barrier(2)
        verdict = ctx.gate.verdict

        async def simultaneous(*args):
            result = await verdict(*args)
            await barrier.wait()
            return result

        monkeypatch.setattr(ctx.gate, "verdict", simultaneous)
        result, _ = await asyncio.wait_for(asyncio.gather(
            followup.submit_reminder(ctx, item.id, request=notice), followup.run(ctx)), 3)
    else:
        result = await followup.submit_reminder(ctx, item.id, request=notice)
    await followup.run(ctx)
    assert len(adapter_mock.sent) == (0 if winner == "owner_reply" else 1)
    if winner != "race":
        assert result.status == ("sent" if winner == "director" else "blocked")
    final = followup.get(ctx, item.bat_id)
    if winner == "owner_reply":
        assert final.status == "replied"
    else:
        assert final.status == "overdue"
        assert (final.snd_id == notice.id) == (result.status == "sent")


@pytest.mark.parametrize("tool", ["outbox.send", "ask.owner"])
async def test_progress_does_not_claim_director_reminder(ctx, monkeypatch, tool):
    from hypo_agent.schema import AgentError, ToolInvocation

    ctx.config.current.routing.followup.route_to_director = True
    ctx.config.current.gate.enforce_label_levels = False

    async def submit_delivery(note):
        note.status, note.submitted_at = "submitted", ctx.now()
        ctx.store.deliveries.put(note)

    monkeypatch.setattr(ctx.runtime, "deliver", submit_delivery)
    item = suggest(ctx, await say(ctx, account="peer-wx"))
    later(ctx, item.timeout_s + 1)
    await followup.run(ctx)
    item = followup.get(ctx, item.bat_id)

    async def invoke(name, **arguments):
        return await ctx.tools.invoke(ctx.nodes.director().id, ToolInvocation(
            dlv_id=item.dlv_id, tool_call_id=name, name=name, arguments=arguments))

    progress = await invoke("commentary.say", target_place="sim_wechat:owner-direct", text="正在核对对方的消息")
    assert progress["status"] == "sent"
    assert ctx.store.sends.require(progress["snd_id"]).dlv_id == item.dlv_id
    assert followup.get(ctx, item.bat_id).snd_id is None
    if tool == "outbox.send":
        result = await invoke(tool, kind="notify_owner", target={"owner_tier": "important"},
                              content=[{"type": "text", "text": "请确认明天的上课时间"}])
        winner = result["snd_id"]
        with pytest.raises(AgentError, match="该跟进已处理"):
            await invoke("ask.owner", question="明天可以调课吗？", options=["同意", "拒绝"],
                         context={"who": "老师", "where": "微信", "quote": "调课", "guess": "需要回复"})
        assert not ctx.store.asks.list(trace_id=item.bat_id)
    else:
        result = await invoke(tool, question="明天可以调课吗？", options=["同意", "拒绝"],
                              context={"who": "老师", "where": "微信", "quote": "调课", "guess": "需要回复"})
        winner = "snd_notice_" + result["ask_id"]
    assert ctx.store.sends.require(winner).status == "sent"
    assert followup.get(ctx, item.bat_id).snd_id == winner
    later(ctx, 181)
    await followup.run(ctx)
    assert followup.get(ctx, item.bat_id).stop_reason == "reminder_sent"
    assert not ctx.store.sends.get(followup.SEND_PREFIX + item.bat_id)


@pytest.mark.parametrize("answer", ["好滴", "豪"])
async def test_owner_reply_blocks_reminder_but_not_worker_result(ctx, adapter_mock, monkeypatch, answer):
    from hypo_agent.schema import Delivery, Executor, Task, TaskReport, ToolInvocation

    question = await say(ctx, account="teacher-wx", text="磁盘故障查清了吗？")
    item = suggest(ctx, question)
    node = ctx.nodes.director()
    origin = Delivery(id=new_id("dlv"), trace_id=question.bat_id, node_id=node.id, events=[question],
                      expect="reply", reply_place=ctx.inbox.event_place(question), status="finished")
    ctx.store.deliveries.put(origin)
    task = Task(id=new_id("tsk"), trace_id=origin.trace_id, owner_node=node.id, title="磁盘排查",
                brief="核对目录占用", executor=Executor(kind="pi_worker"), status="done", updated_at=ctx.now())
    ctx.store.tasks.put(task)
    later(ctx, 1)
    await say(ctx, account="fixture-owner", from_self=True, text=answer)
    reminder = ctx.gate.owner_request("important", followup.reminder_text(item), trace_id=origin.trace_id,
                                      request_id=followup.SEND_PREFIX + origin.trace_id)
    assert ctx.gate.cancel_stale_send(reminder)
    assert reminder.verdict.reason == "owner_already_replied"

    async def submit(note):
        note.status = "submitted"
        ctx.store.deliveries.put(note)

    monkeypatch.setattr(ctx.runtime, "deliver", submit)
    report = TaskReport(tsk_id=task.id, executor_ref="test", result="done", summary="已确认磁盘被备份占满")
    await ctx.worker_manager._deliver_note(task, origin.id, report, "reports/check.md")
    note = ctx.store.deliveries.require(f"dlv_worker_{task.id}")
    result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=note.id, tool_call_id="report",
        name="outbox.send", arguments={"target": {"owner_tier": "important"}, "kind": "notify_owner",
                                       "content": [{"type": "text", "text": report.summary}]}))
    assert result["status"] == "sent"
    assert len(adapter_mock.sent) == 1


@pytest.mark.parametrize("answer", ["我想买 star 了", "不是这超凡把我屏蔽了"])
async def test_unrelated_group_comment_does_not_cancel_answer(ctx, answer):
    from hypo_agent.schema import Delivery

    question = await say(ctx, account="fixture-peer", place="project", kind="group",
                         text="明天几点开会？", mention=True)
    delivery = Delivery(id=new_id("dlv"), trace_id=question.bat_id, node_id=ctx.nodes.director().id,
                        events=[question], expect="reply", reply_place=ctx.inbox.event_place(question))
    later(ctx, 1)
    await say(ctx, account="fixture-owner", from_self=True, place="project", kind="group", text=answer)
    assert ctx.inbox.owner_reply_for_delivery(delivery) is None
    later(ctx, 1)
    reply = await say(ctx, account="fixture-owner", from_self=True, place="project", kind="group",
                      text="下午两点", reply_to=question.id)
    assert ctx.inbox.owner_reply_for_delivery(delivery).id == reply.id


async def test_group_confirmation_stops_after_owner_reply(ctx):
    from hypo_agent.schema import Delivery

    question = await say(ctx, account="fixture-peer", place="project", kind="group",
                         text="明天几点开会？", assistant=True)
    delivery = Delivery(id=new_id("dlv"), trace_id=question.bat_id, node_id=ctx.nodes.director().id,
                        events=[question], expect="task", reply_place=ctx.inbox.event_place(question))
    ctx.store.deliveries.put(delivery)
    request = ctx.gate.owner_request("important", "群里有人问开会时间", trace_id=delivery.trace_id)
    request.dlv_id, request.from_node = delivery.id, delivery.node_id
    later(ctx, 1)
    reply = await say(ctx, account="fixture-owner", from_self=True, place="project", kind="group",
                      text="下午两点", reply_to=question.id)
    assert ctx.gate.owner_reply_for_send(request).id == reply.id


@pytest.mark.parametrize("worker_report", [False, True])
async def test_department_handoff_only_exempts_owner_result(ctx, monkeypatch, worker_report):
    from hypo_agent.schema import Delivery, NodeCard, ToolInvocation

    node = ctx.nodes.director()
    manager = NodeCard(id="nd_recipient", name="资料组", kind="manager", scope="查证")
    ctx.store.nodes.put(manager)
    question = await say(ctx, account="teacher-wx", text="论文清单整理好了吗？")
    origin = Delivery(id=new_id("dlv"), trace_id=question.bat_id, node_id=node.id, events=[question],
                      expect="reply", reply_place=ctx.inbox.event_place(question), status="submitted")
    ctx.store.deliveries.put(origin)

    if worker_report:
        origin = Delivery(id=new_id("dlv"), trace_id=question.bat_id, node_id=node.id, events=[],
                          expect="note", reply_place=origin.reply_place, status="submitted",
                          origin_dlv_id=origin.id, facts={"type": "worker_report"})
        ctx.store.deliveries.put(origin)

    async def enqueue(note):
        ctx.store.deliveries.put(note)

    monkeypatch.setattr(ctx.runtime, "deliver", enqueue)
    result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=origin.id, tool_call_id="check",
        name="route.handoff", arguments={"node_id": manager.id, "reason": "核对论文清单并回报主人"}))
    later(ctx, 1)
    reply = await say(ctx, account="fixture-owner", from_self=True, text="好滴")
    text = "论文清单已核对" if worker_report else "老师在问论文清单"
    request = ctx.gate.owner_request("important", text, trace_id=origin.trace_id)
    request.dlv_id, request.from_node = result["dlv_id"], manager.id
    if worker_report:
        assert ctx.gate.owner_reply_for_send(request) is None
    else:
        assert ctx.gate.owner_reply_for_send(request).id == reply.id
    request.target, request.kind = PlaceTarget(place=origin.reply_place), "say"
    assert ctx.gate.owner_reply_for_send(request).id == reply.id
