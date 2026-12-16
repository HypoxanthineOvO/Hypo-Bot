import pytest
from hypo_agent.archive.guide_proposals import enqueue_guide_notes
from hypo_agent.schema import Content, Event, new_id


@pytest.mark.asyncio
async def test_guide_write_obeys_outer_transaction_and_deferred_notice(ctx, guide_case):
    director, old, args = guide_case
    ask_id = new_id("ask")
    director.session_ref = "active_test_session"
    ctx.store.nodes.put(director)
    with pytest.raises(RuntimeError, match="工具结果提交失败"):
        with ctx.store.transaction():
            await ctx.archive.write(args, director.id, "system", ask_id=ask_id, notify=False)
            raise RuntimeError("工具结果提交失败")
    assert ctx.store.asks.get(ask_id) is None
    assert ctx.store.db.execute("SELECT key FROM meta WHERE key LIKE 'guide_%'").fetchall() == []
    assert ctx.store.guides.require(old.id) == old
    with ctx.store.transaction():
        result = await ctx.archive.write(args, director.id, "system", ask_id=ask_id, notify=False)
    assert result.status == "applied" and result.ask_id is None
    ctx.runtime.deliver.assert_not_awaited()
    await enqueue_guide_notes(ctx, "guide_direct_notes:" + ask_id)
    ctx.runtime.deliver.assert_awaited_once()


@pytest.mark.asyncio
async def test_owner_console_event_is_valid_source(ctx, guide_case):
    director, old, args = guide_case
    event = Event(id=new_id("evt"), kind="message", dedup_key="guide:test:source",
        occurred_at=ctx.now(), received_at=ctx.now(), channel_id="console", bat_id="bat_source",
        content=[Content(type="text", text="以后这样说话。")])
    ctx.store.events.put(event)
    args.source_refs = [event.id]
    result = await ctx.archive.write(args, director.id, "system", notify=False)
    assert ctx.store.guides.require(result.id).source_refs == [event.id]
    assert not ctx.store.asks.list()


@pytest.mark.asyncio
async def test_replay_does_not_overwrite_a_newer_version(ctx, guide_case):
    director, old, args = guide_case
    ask_id = new_id("ask")
    first = await ctx.archive.write(args, director.id, "system", ask_id=ask_id, notify=False)
    changed = old.model_copy(update={"body": "期间的新正文", "version": old.version + 1})
    ctx.store.guides.put(changed)
    second = await ctx.archive.write(args, director.id, "system", ask_id=ask_id, notify=False)
    assert second == first
    assert ctx.store.guides.require(old.id) == changed
