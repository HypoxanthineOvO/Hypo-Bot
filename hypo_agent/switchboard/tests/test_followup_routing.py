from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from hypo_agent import followup
from hypo_agent.config.models import Channel
from hypo_agent.inbox.paired_places import save_paired_places
from hypo_agent.judge.actions import ACTION_IDS
from hypo_agent.schema import Content, JudgeResult, JudgeScore, Place, PlaceCard, RawEvent, Sender, new_id
from hypo_agent.switchboard import routing
from hypo_agent.switchboard.processing import pipeline


@pytest.fixture
def mirror_channel(ctx, monkeypatch):
    ctx.config.current.channels.channels.append(Channel(
        id="wechat_owner", kind="simulated", endpoint="http://adapter/wechat_owner",
        token="fixture", seen_from="owner", self_account="owner-wx"))
    monkeypatch.setattr(ctx.runtime, "deliver", AsyncMock())


def set_judgment(ctx, monkeypatch, *, needs_action, immediate=None):
    cfg = ctx.config.current.judges
    cfg.apply_question_rules = False
    cfg.action_judging = cfg.action_infers_needs_action = True
    cfg.action_thresholds = {action: .8 for action in ACTION_IDS}

    def binary(probability):
        choice = "是" if probability >= .5 else "否"
        return JudgeResult(choice=choice, confidence=max(probability, 1 - probability), model="test",
            scores=[JudgeScore(option="是", p=probability), JudgeScore(option="否", p=1 - probability)])

    async def judge_many(ids, inputs):
        answers = {
            "matter": JudgeResult(choice="chat", confidence=1, model="test"),
            "owner_node": JudgeResult(choice="none", confidence=1, model="test"),
            "mention_intent": JudgeResult(choice="serious", confidence=1, model="test"),
            "chime_in": JudgeResult(choice="help_or_fix", confidence=1, model="test"),
            "about_owner": binary(.9),
            "needs_action": binary(needs_action),
            "urgent": binary(.1),
        }
        actions = {"follow_up": .92, immediate: .95}
        answers.update({action: binary(actions.get(action, .1)) for action in ACTION_IDS})
        return {key: answers[key] for key in ids}

    monkeypatch.setattr(ctx.judge, "judge_many", judge_many)


async def receive(ctx, *, text="明天的课可以改到下午吗？", at=None, channel="wechat_owner",
                  room="teacher-direct", kind="direct", account="teacher-wx", owner=False, mention=False):
    raw = RawEvent(dedup_key=f"{channel}:{new_id('evt')}", occurred_at=at or ctx.now(),
        seen_from="owner" if channel in ("wechat_owner", "qq_owner") else "assistant", from_self=owner,
        mentions_assistant=mention, place=Place(id=room, kind=kind, title="测试会话"),
        sender=Sender(account=account, display_name="老师"), content=[Content(type="text", text=text)])
    event, = await ctx.inbox.accept(channel, [raw])
    return event


def close(ctx, event):
    batch = ctx.store.batches.require(event.bat_id)
    if batch.status == "open":
        ctx.switchboard.close(batch, "window")
    return ctx.store.batches.require(batch.id)


async def route_event(ctx, event):
    batch = close(ctx, event)
    await pipeline(ctx, batch)
    return ctx.store.batches.require(batch.id)


def assert_record_only(ctx, batch, reason):
    assert (batch.status, batch.stage) == ("done", "B4")
    assert (batch.tags.route.action, batch.tags.route.reason) == ("record_only", reason)
    assert not ctx.store.deliveries.list(trace_id=batch.id)
    assert not ctx.store.sends.list(trace_id=batch.id)
    ctx.runtime.deliver.assert_not_awaited()
    entry, = ctx.store.journal.list(trace_id=batch.id, module="B4", action="route")
    detail = entry.detail
    assert detail["rule_number"] == 5 and detail["rule_text"] == "其余消息只记流水账"
    assert [rule["number"] for rule in detail["rules"] if rule["matched"]] == [5]
    return next(check for check in detail["checks"] if check["name"] == "需要处理")


async def test_followup_closed_by_owner_reply_before_routing(ctx, monkeypatch, mirror_channel):
    set_judgment(ctx, monkeypatch, needs_action=.73)
    question = await receive(ctx, at=ctx.now() - timedelta(seconds=13))
    close(ctx, question)
    reply = await receive(ctx, text="可以，改到下午。", owner=True, account="owner-wx",
                          at=question.occurred_at + timedelta(seconds=13))
    batch = await route_event(ctx, question)

    item = followup.get(ctx, batch.id)
    assert (item.status, item.stop_reason, item.reply_evt_id) == ("replied", "owner_replied", reply.id)
    assert item.replied_at - item.started_at == timedelta(seconds=13)
    assert batch.tags.matter.needs_action == pytest.approx(.73)
    assert [(name, score.probability) for name, score in batch.tags.actions.items() if score.suggested] == [
        ("follow_up", .92)]
    check = assert_record_only(ctx, batch, routing.FOLLOWUP_OWNER_REPLIED)
    assert check["value"] == pytest.approx(.73) and check["met"] is True


async def test_waiting_followup_sends_reminder_only_at_due_time(ctx, monkeypatch, mirror_channel, adapter_mock):
    ctx.config.current.routing.followup.route_to_director = False
    set_judgment(ctx, monkeypatch, needs_action=.73)
    batch = await route_event(ctx, await receive(ctx))
    item = followup.get(ctx, batch.id)
    assert item.status == "waiting"
    assert_record_only(ctx, batch, routing.FOLLOWUP_WAITING)

    await followup.run(ctx)
    assert not adapter_mock.sent
    ctx.clock_offset_s += item.timeout_s + 1
    await followup.run(ctx)
    item = followup.get(ctx, batch.id)
    assert (item.status, item.stop_reason) == ("overdue", "reminder_sent")
    assert ctx.store.sends.require(item.snd_id).status == "sent"
    assert len(adapter_mock.sent) == 1


@pytest.mark.parametrize("action", ["notify_now", "record_todo", "update_records", "record_idea", "save", "delegate"])
async def test_immediate_action_alongside_followup_still_routes(ctx, monkeypatch, mirror_channel, action):
    set_judgment(ctx, monkeypatch, needs_action=.38, immediate=action)
    batch = await route_event(ctx, await receive(ctx))
    assert batch.tags.actions["follow_up"].suggested and batch.tags.actions[action].suggested
    assert batch.tags.matter.needs_action == 1
    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    assert batch.tags.route.action in ("director", "direct")
    ctx.runtime.deliver.assert_awaited_once_with(delivery)


async def test_unaddressed_group_followup_does_not_inflate_needs_action(ctx, monkeypatch, mirror_channel):
    set_judgment(ctx, monkeypatch, needs_action=.38)
    batch = await route_event(ctx, await receive(ctx, room="discussion", kind="group"))
    assert batch.tags.actions["follow_up"].suggested
    assert followup.get(ctx, batch.id) is None
    assert batch.tags.matter.needs_action == pytest.approx(.38)
    check = assert_record_only(ctx, batch, routing.FOLLOWUP_ONLY_RECORD)
    assert check["value"] == pytest.approx(.38) and check["met"] is False


async def test_group_mention_still_matches_group_rule_before_needs_action(ctx, monkeypatch, mirror_channel):
    set_judgment(ctx, monkeypatch, needs_action=.73)
    card = ctx.store.places.require("sim_qq:project-group")
    card.speak_policy = "authorized"
    ctx.store.places.put(card)
    event = await receive(ctx, channel="sim_qq", room="project-group", kind="group",
                          account="junior-qq", mention=True)
    batch = await route_event(ctx, event)
    assert batch.tags.route.reason == routing.GROUP_SERIOUS
    assert ctx.store.deliveries.list(trace_id=batch.id)


async def test_followup_only_paired_group_can_still_chime_in(ctx, monkeypatch, mirror_channel):
    set_judgment(ctx, monkeypatch, needs_action=.73)
    for channel, view in (("qq", "assistant"), ("qq_owner", "owner")):
        ctx.config.current.channels.channels.append(Channel(id=channel, kind="simulated",
            endpoint=f"http://adapter/{channel}", token="fixture", seen_from=view, self_account=f"{view}-qq",
            paired_with="qq_owner" if view == "assistant" else None))
    assistant_place = "qq:bot-room"
    ctx.store.places.put(PlaceCard(place_key=assistant_place, kind="group", title="测试会话",
                                   speak_policy="authorized", chime_in=True))
    event = await receive(ctx, channel="qq_owner", room="group:room", kind="group")
    save_paired_places(ctx.store, assistant_place, "qq_owner:group:room")
    batch = await route_event(ctx, event)
    assert batch.tags.actions["follow_up"].suggested
    assert batch.tags.matter.needs_action == pytest.approx(.73)
    assert batch.tags.route.reason == routing.GROUP_CHIME_IN
    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    assert delivery.reply_place == assistant_place
