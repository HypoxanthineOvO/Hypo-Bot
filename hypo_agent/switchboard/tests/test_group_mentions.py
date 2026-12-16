import asyncio
from unittest.mock import AsyncMock

import pytest

from hypo_agent.schema import (Content, GroupMemberRole, JudgeResult, JudgeScore, Person, PersonProfile, Place,
    PlaceCard, PlaceProfile, RawEvent, Sender, effective_speak_policy, is_vip_person, new_id)
from hypo_agent.switchboard.routing import GROUP_CONFIRMATION, GROUP_PLAYFUL, GROUP_SERIOUS, choose_route
from hypo_agent.switchboard.state import empty_tags

from .helpers import accept, mock_effects, pump


@pytest.mark.parametrize("fields, expected", [
    ({}, "unverified"), ({"allow_assistant_speak": True}, "authorized"),
    ({"allow_assistant_speak": False}, "silent"),
    ({"allow_assistant_speak": False, "speak_policy": "authorized"}, "authorized"),
    ({"allow_assistant_speak": True, "speak_policy": "unverified"}, "unverified"),
])
def test_old_and_new_place_policies(fields, expected):
    place = PlaceCard(place_key="im:group", title="群", kind="group", **fields)
    assert effective_speak_policy(place) == expected
    assert effective_speak_policy(None) == "unverified"


@pytest.mark.parametrize("profile, expected", [
    (None, False), ({"priority": "normal"}, False), ({"priority": "vip"}, True),
    ({"is_teacher": True}, True), ({"followup_tier": "lenient_teacher"}, True),
    ({"followup_tier": "teacher"}, True), ({"relationship": "亲人"}, True),
    ({"relationship": "爸爸"}, True),
])
def test_vip_identity(profile, expected):
    person = Person(id="ps_test", name="甲", profile=profile)
    assert is_vip_person(person) is expected
    assert is_vip_person(person.model_copy(update={"is_owner": True}))
    assert not is_vip_person(None)


@pytest.mark.parametrize("policy,confirmed,priority,intent,needs,bound,expected", [
    ("silent", False, "normal", "serious", .1, True, "record_only"),
    ("silent", True, "vip", "playful", .9, True, "direct"),
    ("unverified", True, "vip", "serious", .1, True, "director"),
    ("authorized", False, "normal", "filler", .1, True, "director"),
    ("authorized", True, "normal", "serious", .1, True, "direct"),
    ("authorized", True, "normal", "playful", .1, False, "director"),
    ("authorized", True, "normal", "troll_or_inject", .1, True, "record_only"),
    ("authorized", True, "normal", "troll_or_inject", .9, True, "direct"),
    ("authorized", True, "normal", "filler", .1, True, "record_only"),
    ("authorized", True, "normal", None, .1, True, "record_only"),
    ("authorized", True, "vip", "troll_or_inject", .1, True, "direct"),
    ("authorized", True, "vip", "playful", .1, False, "director"),
    ("authorized", True, "vip", None, .1, True, "direct"),
    ("authorized", True, "vip", "filler", .1, True, "record_only"),
    ("authorized", True, "vip", "filler", .9, False, "director"),
])
def test_group_mention_route(ctx, policy, confirmed, priority, intent, needs, bound, expected):
    from hypo_agent.schema import OwnerNode, Tags

    tags = Tags.model_validate(empty_tags().model_dump())
    assert tags.mention_intent is None
    tags.person.known = tags.to_assistant = True
    tags.mention_intent = intent
    tags.matter.needs_action = needs
    if bound:
        tags.owner_node = [OwnerNode(node_id="nd_bound", confidence=.2, by="binding")]
    person = Person(id="ps_test", name="甲", confirmed_by_owner=confirmed, profile=PersonProfile(priority=priority))
    place = PlaceCard(place_key="im:group", title="群", kind="group", speak_policy=policy)
    route = choose_route(tags, ctx.config.current.routing, "nd_director", place=place, person=person)
    assert route.action == expected
    direct = place.model_copy(update={"kind": "direct"})
    legacy = choose_route(tags, ctx.config.current.routing, "nd_director")
    assert choose_route(tags, ctx.config.current.routing, "nd_director", place=direct, person=person) == legacy


async def test_repeated_mentions_use_recent_history_and_persist_intent(ctx, tmp_path):
    mock_effects(ctx)
    key = "sim_qq:project-group"
    place = ctx.store.places.require(key)
    place.speak_policy = "authorized"
    ctx.store.places.put(place)
    fixture = tmp_path / "intents.yaml"
    fixture.write_text(
        "rules:\n"
        "  - {question: mention_intent, keywords: [玩笑], choice: playful, confidence: 0.93}\n"
        "  - {question: mention_intent, keywords: [纠缠], choice: troll_or_inject, confidence: 0.93}\n"
        "  - {question: mention_intent, keywords: [道歉], choice: serious, confidence: 0.93}\n",
        encoding="utf-8")
    judges = ctx.config.current.judges
    judges.fixture = str(fixture)
    judges.merge_owner_node = True
    judges.context_fields = []
    original = ctx.judge.judge_many
    ctx.judge.judge_many = AsyncMock(side_effect=original)
    for text, intent, action in [
        ("开个玩笑", "playful", "direct"), ("继续纠缠", "troll_or_inject", "record_only"),
        ("认真道歉", "serious", "direct"),
    ]:
        ctx.clock_offset_s += .01
        batch = await pump(ctx, await accept(ctx, text=text, mention=True))
        assert batch.tags.mention_intent == intent
        assert batch.tags.route.action == action
        deliveries = ctx.store.deliveries.list(trace_id=batch.id)
        if intent == "playful":
            delivery, = deliveries
            assert (batch.tags.route.reason, delivery.expect, delivery.reply_place) == (GROUP_PLAYFUL, "reply", key)
        for delivery in deliveries:
            delivery.status = "finished"
            ctx.store.deliveries.put(delivery)
    params = [call.args for call in ctx.judge.judge_many.await_args_list]
    assert len(params) == 3 and all("mention_intent" in ids for ids, _ in params)
    inputs = params[-1][1]
    assert inputs["place"] == "群聊：测试场所" and inputs["speaker"].startswith("他人：")
    assert inputs["mentions"] == "提到助手"
    assert "开个玩笑" in inputs["history"] and "继续纠缠" in inputs["history"]
    assert "认真道歉" not in inputs["history"]
    assert "junior-qq" not in inputs["history"]


@pytest.mark.parametrize("judge_available", [True, False])
async def test_unverified_mention_routes_to_director_without_prompting_owner_confirmation(ctx, judge_available):
    mock_effects(ctx)
    ctx.config.current.runtime.retries = 0
    ctx.judge.set_available(judge_available)
    batch = await pump(ctx, await accept(ctx, text="你好", mention=True))
    assert batch.tags.route.reason == GROUP_CONFIRMATION
    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    assert delivery.tags.route.reason == batch.tags.route.reason
    assert "请先向本人确认" not in delivery.tags.route.reason
    assert delivery.node_id == ctx.nodes.director().id and delivery.reply_place is None
    assert delivery.expect == "task"


def group_raw(ctx, account, name, *, channel="sim_wechat", room="22334455@chatroom",
              title=None, kind="group", from_self=False):
    return RawEvent(dedup_key=f"{channel}:{new_id('evt')}", occurred_at=ctx.now(), from_self=from_self,
        seen_from="owner" if channel == "sim_wechat_owner" else "assistant",
        place=Place(id=room, title=title or room, kind=kind), sender=Sender(account=account, display_name=name),
        content=[Content(type="text", text="大家好")])


async def test_onboarding_uses_paired_group_title_and_safe_roster_once(ctx):
    mock_effects(ctx)
    owner_channel = "sim_wechat_owner"
    peer = ctx.store.persons.require("ps_00000000000000000000000002")
    owner_event = group_raw(ctx, "other-wx", "邻座小林", channel=owner_channel, title="读书小组")
    await ctx.inbox.accept(owner_channel, [owner_event])
    assert not ctx.store.events.list(kind="system")
    owner_place = ctx.store.places.require(f"{owner_channel}:{owner_event.place.id}")
    owner_place.profile = PlaceProfile(key_members=[GroupMemberRole(person_id=peer.id)])
    ctx.store.places.put(owner_place)
    known_account = next(account.account for account in ctx.owner().accounts if account.channel_id == "sim_wechat")
    account_like = ["wxid_example_account", "d41d8cd98f00b204e9800998ecf8427e"]
    first = group_raw(ctx, "unlisted", "纸鸢")
    changed = group_raw(ctx, "unlisted", "后来改名")
    events = [first, group_raw(ctx, known_account, "本人显示名"),
              group_raw(ctx, "wxid_first", account_like[0]), group_raw(ctx, "wxid_second", account_like[1]),
              group_raw(ctx, "bare-account", "bare-account")]
    await asyncio.gather(ctx.inbox.accept("sim_wechat", events),
                         ctx.inbox.accept("sim_wechat", [first, changed]))
    checkin, = ctx.store.events.list(kind="system")
    summary = checkin.payload["summary"]
    assert "读书小组" in summary and "纸鸢" in summary and "邻座小林" in summary
    assert peer.name in summary and ctx.owner().name in summary
    assert all(value not in summary for value in [*account_like, "bare-account", owner_event.place.id, "后来改名"])
    assert "允许助手发言" in summary and "保持静默" in summary and "什么语气" in summary
    routed = await pump(ctx, ctx.store.batches.require(checkin.bat_id))
    delivery, = ctx.store.deliveries.list(trace_id=routed.id)
    assert delivery.node_id == ctx.nodes.director().id and delivery.expect == "note" and delivery.reply_place is None
    assert delivery.events[0].payload["type"] == "group_onboarding"
    assert ctx.store.events.require(checkin.payload["source_event_id"]).place.id == owner_event.place.id


async def test_onboarding_skips_self_echo_direct_and_configured_groups(ctx):
    events = [group_raw(ctx, "assistant-wx", "助理", from_self=True),
              group_raw(ctx, "unlisted", "纸鸢", room="private", kind="direct")]
    for policy in ("authorized", "silent", "unverified", "legacy"):
        event = group_raw(ctx, "unlisted", "纸鸢", room=f"{policy}@chatroom")
        fields = {"allow_assistant_speak": False} if policy == "legacy" else {"speak_policy": policy}
        ctx.store.places.put(PlaceCard(place_key=f"sim_wechat:{event.place.id}", title="群", kind="group", **fields))
        events.append(event)
    await ctx.inbox.accept("sim_wechat", events)
    assert not ctx.store.events.list(kind="system")


@pytest.mark.parametrize("scores,expected_intent,expected_action,text", [
    ({"serious": 0.58, "playful": 0.39, "troll_or_inject": 0.02, "filler": 0.01}, "serious", "direct", "查进度"),
    ({"serious": 0.40, "playful": 0.52, "troll_or_inject": 0.05, "filler": 0.03}, "playful", "direct", "硬件组是不是可以解散了"),
    ({"serious": .40, "playful": .52, "troll_or_inject": .05, "filler": .03}, "serious", "direct", "你搞错了吧？"),
    ({"serious": .40, "playful": .52, "troll_or_inject": .05, "filler": .03}, "serious", "direct", "先停发布！核实版本！"),
    ({"serious": 0.30, "playful": 0.20, "troll_or_inject": 0.45, "filler": 0.05}, None, "record_only", "核实密码"),
])
async def test_split_positive_mention_intent_scores_route_or_drop(ctx, scores, expected_intent, expected_action, text):
    mock_effects(ctx)
    place = ctx.store.places.require("sim_qq:project-group")
    place.speak_policy = "authorized"
    ctx.store.places.put(place)
    judges = ctx.config.current.judges
    judges.merge_owner_node = True
    judges.context_fields = []
    original = ctx.judge.judge_many
    top_choice, top_conf = max(scores.items(), key=lambda pair: pair[1])

    async def split_judge(ids, inputs):
        res = await original(ids, inputs)
        if "needs_action" in res:
            res["needs_action"] = JudgeResult(
                choice="是", confidence=0.6, model="fake-test",
                scores=[JudgeScore(option="是", p=0.6), JudgeScore(option="否", p=0.4)],
            )
        if "mention_intent" in res:
            res["mention_intent"] = JudgeResult(
                choice=top_choice, confidence=top_conf, model="fake-test",
                scores=[JudgeScore(option=k, p=v) for k, v in scores.items()],
            )
        return res

    ctx.judge.judge_many = split_judge
    batch = await pump(ctx, await accept(ctx, text=text, mention=True))
    assert batch.tags.mention_intent == expected_intent
    if expected_intent == "serious":
        assert batch.tags.route.reason == GROUP_SERIOUS
    assert batch.tags.route.action == expected_action


@pytest.mark.parametrize("other,waiting", [(False, False), (False, True), (True, False)])
async def test_realtime_late_attachment_mention(ctx, other, waiting):
    from hypo_agent.realtime import superseded
    from hypo_agent.schema import AgentError
    from hypo_agent.switchboard.judge_wait import unavailable

    mock_effects(ctx)
    original = await accept(ctx, mention=True)
    first = ctx.store.events.require(original.event_ids[0])
    supplement, = await ctx.inbox.accept("sim_qq", [RawEvent(
        dedup_key="sim_qq:attachment-update:late", occurred_at=ctx.now(), seen_from="assistant",
        from_self=False, place=first.place, sender=Sender(account="other" if other else first.sender.account,
        display_name="末条发言人"), reply_to=first.dedup_key.split(":", 1)[1],
        content=[{"type": "text", "text": "[补收附件]"}])])
    batch = ctx.store.batches.require(supplement.bat_id)
    if batch.status == "open":
        ctx.switchboard.close(batch, "window")
    assert bool(superseded(ctx, original.id)) == (not other)
    if waiting:
        await unavailable(ctx, batch, AgentError("unavailable", "不可用").error, ctx.config.current, retried=True)
        batch = ctx.store.batches.require(batch.id)
        assert batch.status == "waiting_judge"
    else:
        batch = await pump(ctx, batch)
    assert batch.tags.to_assistant == (not other)
    last = ctx.store.events.require(supplement.id)
    assert not last.addressed_to_assistant and last.content[0].text == "[补收附件]"
    assert last.sender.display_name == "末条发言人"
