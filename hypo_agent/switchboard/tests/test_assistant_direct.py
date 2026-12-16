from unittest.mock import AsyncMock

import pytest

from hypo_agent.judge.actions import ACTION_IDS, LOOK
from hypo_agent.schema import JudgeResult, JudgeScore, Place, PlaceCard, RawEvent, Sender, new_id
from .helpers import mock_effects, pump


ROOM = "test-assistant-direct"
PLACE_KEY = f"sim_wechat:{ROOM}"


def binary(probability):
    return JudgeResult(choice="是" if probability >= .5 else "否", confidence=max(probability, 1 - probability),
        model="fixture", scores=[JudgeScore(option="是", p=probability), JudgeScore(option="否", p=1 - probability)])


@pytest.fixture
def dispatch(ctx, monkeypatch):
    mock_effects(ctx)
    judges = ctx.config.current.judges
    judges.skip_folded_places = True
    judges.apply_question_rules = False
    judges.action_judging = judges.action_infers_needs_action = True
    judges.action_thresholds = {action: .8 for action in ACTION_IDS}
    ownership = JudgeResult(choice="none", confidence=1, model="fixture")
    answers = {action: binary(.9 if action == LOOK else .1) for action in ACTION_IDS} | {
        "matter": JudgeResult(choice="question", confidence=1, model="fixture"),
        "owner_node": ownership,
        "about_owner": binary(.1), "needs_action": binary(.53), "urgent": binary(.1),
        "mention_intent": JudgeResult(choice="serious", confidence=1, model="fixture"),
    }

    async def judge_many(ids, inputs):
        return {key: answers[key] for key in ids}

    monkeypatch.setattr(ctx.judge, "judge_many", AsyncMock(side_effect=judge_many))
    monkeypatch.setattr(ctx.judge, "judge", AsyncMock(return_value=ownership))
    return ownership


async def receive(ctx, *, text="difix3d是什么", view="assistant", kind="direct", passive=False, from_self=False):
    channel = "sim_wechat" if view == "assistant" else "sim_wechat_owner"
    raw = RawEvent(dedup_key=f"{channel}:{new_id('evt')}", occurred_at=ctx.now(), seen_from=view, from_self=from_self,
        place=Place(id=ROOM, kind=kind, title="测试会话"), sender=Sender(account="fixture-wx", display_name="测试发言人"),
        content=[{"type": "text", "text": text}], passive_system=passive)
    event, = await ctx.inbox.accept(channel, [raw])
    return event, ctx.store.batches.require(event.bat_id)


async def process(ctx, batch):
    if batch.status == "open":
        ctx.switchboard.close(batch, "window")
    return await pump(ctx, ctx.store.batches.require(batch.id))


@pytest.mark.parametrize("target,text,attention", [
    ("low", "difix3d是什么", "normal"), ("none", "你好，我是新同学", "folded"),
    ("bound", "你好，我是新同学", "normal"), ("confident", "difix3d是什么", "normal"),
])
async def test_assistant_direct_replies_below_needs_action_threshold(ctx, dispatch, target, text, attention):
    manager = next(node for node in ctx.store.nodes.list() if node.kind == "manager")
    ctx.store.places.put(PlaceCard(place_key=PLACE_KEY, kind="direct", title="测试会话", attention=attention))
    if target == "bound":
        manager.places.append(PLACE_KEY)
        ctx.store.nodes.put(manager)
    elif target in ("low", "confident"):
        dispatch.choice, dispatch.confidence = manager.id, .49 if target == "low" else .9

    event, batch = await receive(ctx, text=text)
    batch = await process(ctx, batch)

    assert batch.tags.to_assistant and not batch.tags.from_owner
    assert batch.tags.matter.needs_action == pytest.approx(.53)
    assert batch.tags.matter.needs_action < ctx.config.current.routing.needs_action_threshold
    assert batch.tags.actions[LOOK].suggested
    expected = manager.id if target in ("bound", "confident") else ctx.nodes.director().id
    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    assert delivery.node_id == expected
    assert (delivery.expect, delivery.reply_place, delivery.events[0].id) == ("reply", PLACE_KEY, event.id)
    assert "原会话答复" in delivery.facts["reply_instruction"]
    ctx.runtime.deliver.assert_awaited_once_with(delivery)
    row, = ctx.store.journal.list(trace_id=batch.id, module="B4", action="route")
    assert row.detail["rule_number"] == 14
    assert [rule["number"] for rule in row.detail["rules"] if rule["matched"]] == [14]
    assert row.detail["checks"][0]["met"] == (target in ("bound", "confident"))


async def test_passive_assistant_direct_is_recorded_before_folded_filter(ctx, dispatch):
    ctx.store.places.put(PlaceCard(place_key=PLACE_KEY, kind="direct", title="测试会话", attention="folded"))
    _, batch = await receive(ctx, text="系统回执", passive=True)
    batch = await process(ctx, batch)

    assert batch.tags.route.action == "record_only"
    row, = ctx.store.journal.list(trace_id=batch.id, module="B4", action="route")
    assert row.detail["attention"] == "passive_system"
    ctx.judge.judge_many.assert_not_awaited()
    ctx.runtime.deliver.assert_not_awaited()
    assert not ctx.store.deliveries.list(trace_id=batch.id)


async def test_assistant_direct_delivers_when_passive_receipt_is_last_in_batch(ctx, dispatch):
    ctx.config.current.routing.rhythm.batch_direct = True
    message, _ = await receive(ctx)
    receipt, batch = await receive(ctx, text="系统回执", passive=True)
    assert batch.event_ids == [message.id, receipt.id]
    batch = await process(ctx, batch)

    delivery, = ctx.store.deliveries.list(trace_id=batch.id)
    assert delivery.expect == "reply" and delivery.reply_place == PLACE_KEY
    assert "原会话答复" in delivery.facts["reply_instruction"]


@pytest.mark.parametrize("view,kind", [("owner", "direct"), ("assistant", "group")])
async def test_other_scenes_keep_original_needs_action_threshold(ctx, dispatch, view, kind):
    _, batch = await receive(ctx, view=view, kind=kind)
    batch = await process(ctx, batch)

    assert batch.tags.matter.needs_action == pytest.approx(.53)
    assert batch.tags.route.action == "record_only"
    ctx.runtime.deliver.assert_not_awaited()


async def test_assistant_direct_echo_is_not_delivered(ctx, dispatch):
    event, batch = await receive(ctx, from_self=True)

    assert event.disposition == "ignored" and batch.status == "done"
    ctx.runtime.deliver.assert_not_awaited()
    assert not ctx.store.deliveries.list(trace_id=batch.id)
