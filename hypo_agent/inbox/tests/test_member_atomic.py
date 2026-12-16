from unittest.mock import AsyncMock
import pytest
from test_members import joined, seed_legacy_member_restore


@pytest.mark.asyncio
async def test_member_downgrade_rolls_back_with_event(ctx, monkeypatch):
    before = ctx.store.places.require("sim_qq:project-group")
    def fail_on_event(*args, **kwargs):
        assert ctx.store.depth > 0
        assert ctx.store.places.require(before.place_key).audience_level == 0
        raise RuntimeError("事件落盘前中断")
    monkeypatch.setattr(ctx.store.events, "put", fail_on_event)
    monkeypatch.setattr(ctx.gate, "send_ask_notice", AsyncMock())
    with pytest.raises(RuntimeError):
        await ctx.inbox.accept("sim_qq", [joined(ctx)])
    assert ctx.store.places.require(before.place_key) == before
    assert ctx.store.asks.list() == []
    assert ctx.store.events.list() == []
    assert ctx.store.batches.list() == []
    ctx.gate.send_ask_notice.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["保持公开", "expired"])
async def test_member_rejection_and_expiry_never_restore_permissions(ctx, monkeypatch, decision):
    monkeypatch.setattr(ctx.gate, "send_ask_notice", AsyncMock())
    ask = await seed_legacy_member_restore(ctx)
    if decision == "expired":
        ctx.clock_offset_s += ctx.config.current.gate.ask_ttl_s + 1
        await ctx.gate.expire(ask.id)
    else:
        await ctx.gate.answer(ask.id, decision, None, "console")
    assert ctx.store.places.require("sim_qq:project-group").audience_level == 0


@pytest.mark.asyncio
async def test_place_type_and_title_come_from_adapter_but_privileges_do_not(ctx):
    from test_inbox import raw
    event = raw(ctx, "sim_qq:known-place")
    place = ctx.store.places.require("sim_qq:project-group")
    place.peer_person_id = ctx.owner().id
    ctx.store.places.put(place)
    event.place.title, event.place.kind = "新的场所名字", "direct"
    await ctx.inbox.accept("sim_qq", [event])
    updated = ctx.store.places.require(place.place_key)
    assert updated.kind == "direct" and updated.title == "新的场所名字"
    assert updated.audience_level == place.audience_level
    assert updated.peer_person_id == place.peer_person_id and updated.rhythm == place.rhythm
    event = raw(ctx, "sim_qq:new-place")
    event.place.id, event.place.title = "new-group", "新群"
    await ctx.inbox.accept("sim_qq", [event])
    created = ctx.store.places.require("sim_qq:new-group")
    assert created.audience_level == 0 and created.peer_person_id is None
    assert created.kind == event.place.kind and created.title == "新群"
