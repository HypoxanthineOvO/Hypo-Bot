from unittest.mock import AsyncMock, Mock
import pytest
from hypo_agent.schema import AskOwnerArgs, Label, PlaceTarget, SendContent, SendRequest, new_id
from test_inbox import raw


def joined(ctx, key="sim_qq:member-one"):
    event = raw(ctx, key)
    event.kind, event.content = "member_joined", []
    return event


@pytest.mark.asyncio
async def test_member_joined_downgrades_without_asking(ctx, monkeypatch):
    place = ctx.store.places.require("sim_qq:project-group")
    place.audience_level = 2
    ctx.store.places.put(place)
    assign = Mock(side_effect=AssertionError("成员事件不能进总机"))
    monkeypatch.setattr(ctx.switchboard, "assign", assign)
    notice = AsyncMock()
    monkeypatch.setattr(ctx.gate, "send_ask_notice", notice)
    event = (await ctx.inbox.accept("sim_qq", [joined(ctx)]))[0]
    assert event.kind == "member_joined"
    assert ctx.store.places.require(place.place_key).audience_level == 0
    batch = ctx.store.batches.require(event.bat_id)
    assert batch.status == "done" and batch.event_ids == [event.id]
    assert batch.closed_at and batch.config_version
    assert not ctx.store.asks.list() and "ask_id" not in event.payload
    notice.assert_not_awaited()
    assert not any(j.module in ("B1", "B2", "B3", "B4", "B5") for j in ctx.store.journal.list(trace_id=batch.id))
    assign.assert_not_called()
    request = SendRequest(id=new_id("snd"), trace_id=batch.id, from_node="core", kind="say",
        target=PlaceTarget(place=place.place_key), content=[SendContent(type="text", text="项目进展")],
        content_hash="limited", extra_labels=[Label(info_class="project_progress", node_id="nd_00000000000000000000000002")])
    assert (await ctx.gate.submit(request)).status == "waiting_ask"


@pytest.mark.asyncio
async def test_member_event_duplicate_does_not_downgrade_manually_restored_place(ctx, monkeypatch):
    monkeypatch.setattr(ctx.gate, "send_ask_notice", AsyncMock())
    incoming = joined(ctx)
    first = (await ctx.inbox.accept("sim_qq", [incoming]))[0]
    place = ctx.store.places.require("sim_qq:project-group")
    place.audience_level = 2
    ctx.store.places.put(place)
    assert (await ctx.inbox.accept("sim_qq", [incoming]))[0] == first
    assert ctx.store.places.require(place.place_key).audience_level == 2
    assert not ctx.store.asks.list()
    ctx.gate.send_ask_notice.assert_not_awaited()


async def seed_legacy_member_restore(ctx):
    event, = await ctx.inbox.accept("sim_qq", [joined(ctx)])
    key = event.payload["place_key"]
    ask = await ctx.gate.ask(event.bat_id, "core", AskOwnerArgs(question="恢复旧可见等级吗？",
        options=["恢复", "保持公开"], context={"who": "", "where": "", "quote": "", "guess": ""}),
        bound_kind="member_restore", notify=False)
    ctx.inbox.put_member_meta("inbox:members:" + ask.id,
        {"place_key": key, "audience_level": 2, "event_id": event.id, "applied": False})
    return ask


@pytest.mark.parametrize("newer_join", [False, True])
async def test_legacy_member_restore_answer_uses_latest_event(ctx, newer_join):
    ask = await seed_legacy_member_restore(ctx)
    key = "sim_qq:project-group"
    if newer_join:
        await ctx.inbox.accept("sim_qq", [joined(ctx, "sim_qq:member-two")])
    await ctx.gate.answer(ask.id, "恢复", None, "console")
    assert ctx.store.places.require(key).audience_level == (0 if newer_join else 2)
    assert [item.id for item in ctx.store.asks.list()] == [ask.id]


@pytest.mark.asyncio
async def test_public_group_member_join_does_not_ask(ctx, monkeypatch):
    place = ctx.store.places.require("sim_qq:project-group")
    place.audience_level = 0
    ctx.store.places.put(place)
    monkeypatch.setattr(ctx.gate, "send_ask_notice", AsyncMock())
    event = (await ctx.inbox.accept("sim_qq", [joined(ctx)]))[0]
    assert ctx.store.batches.require(event.bat_id).status == "done"
    assert ctx.store.asks.list() == []
    ctx.gate.send_ask_notice.assert_not_called()
