from unittest.mock import AsyncMock
import pytest
from hypo_agent.inbox.details import DUPLICATE_SQL
from test_inbox import raw
from test_members import joined


@pytest.fixture(autouse=True)
def batch_detail_stub(ctx, monkeypatch):
    monkeypatch.setattr(ctx.switchboard, "batch_detail", lambda batch: {"kind": "batch",
        "event_count": len(batch.event_ids), "close_reason": batch.close_reason, "rhythm": {
            "window_s": 1, "max_size": 20, "max_wait_s": 5, "cooldown_s": 10,
            "cooldown_applied": False}}, raising=False)


@pytest.mark.asyncio
async def test_accept_details_describe_source_content_and_ignore_reason(ctx):
    incoming = raw(ctx)
    first = (await ctx.inbox.accept("sim_qq", [incoming]))[0]
    for _ in range(3):
        assert (await ctx.inbox.accept("sim_qq", [incoming]))[0] == first
    ignored = (await ctx.inbox.accept("sim_qq", [raw(ctx, "sim_qq:self-detail", from_self=True)]))[0]
    entries = [entry for entry in ctx.store.journal.list() if entry.module == "A3"]
    detail = next(entry.detail for entry in entries if entry.evt_id == first.id and not entry.detail["duplicate"])
    assert detail["kind"] == "accept"
    assert detail["channel"] == {"id": "sim_qq", "name": "QQ·助手"}
    assert detail["place"] == {"id": "sim_qq:project-group", "name": incoming.place.title}
    assert detail["event_kind"] == "message" and detail["content_count"] == 1
    assert not detail["ignored"] and detail["ignore_reason"] is None
    duplicate, = (entry.detail for entry in entries if entry.evt_id == first.id and entry.detail["duplicate"])
    assert duplicate["content_count"] == 1
    skipped = next(entry.detail for entry in entries if entry.evt_id == ignored.id)
    assert skipped["ignored"] and skipped["ignore_reason"] == "助手账号自己发出的消息"
    assert incoming.sender.account not in str([entry.detail for entry in entries])
    plan, = ctx.store.db.execute('EXPLAIN QUERY PLAN ' + DUPLICATE_SQL, (first.bat_id, first.id))
    assert 'SEARCH journal USING INDEX ix_journal_trace_id (<expr>=?)' == plan[3]


@pytest.mark.asyncio
async def test_member_details_preserve_original_downgrade_on_duplicate(ctx, monkeypatch):
    monkeypatch.setattr(ctx.gate, "send_ask_notice", AsyncMock())
    incoming = joined(ctx)
    first = (await ctx.inbox.accept("sim_qq", [incoming]))[0]
    place = ctx.store.places.require("sim_qq:project-group")
    place.audience_level = 2
    ctx.store.places.put(place)
    assert not ctx.store.asks.list()
    await ctx.inbox.accept("sim_qq", [incoming])
    entries = [entry for entry in ctx.store.journal.list() if entry.module == "A3" and entry.action == "accept"]
    assert len(entries) == 2
    for entry in entries:
        assert entry.evt_id == first.id and entry.detail["event_kind"] == "member_joined"
        assert entry.detail["previous_level"] == 2 and entry.detail["new_level"] == 0
    assert [entry.detail["duplicate"] for entry in entries] == [False, True]
    assert ctx.store.places.require("sim_qq:project-group").audience_level == 2


@pytest.mark.asyncio
async def test_inbox_persists_switchboard_batch_detail_without_reconstructing(ctx, monkeypatch):
    expected = {"kind": "batch", "event_count": 1, "close_reason": None, "rhythm": {
        "window_s": 3, "max_size": 4, "max_wait_s": 9, "cooldown_s": 2, "cooldown_applied": False}}
    monkeypatch.setattr(ctx.switchboard, "batch_detail", lambda batch: expected, raising=False)
    event = (await ctx.inbox.accept("sim_qq", [raw(ctx)]))[0]
    entry = next(entry for entry in ctx.store.journal.list(trace_id=event.bat_id) if entry.module == "B5")
    assert entry.detail == expected
