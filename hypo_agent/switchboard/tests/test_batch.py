import pytest
from hypo_agent.schema import RawEvent, Place, Sender, Content


@pytest.mark.asyncio
async def test_group_batch_closes_on_clock_window(ctx):
    raw = RawEvent(dedup_key="sim_qq:batch-test", occurred_at=ctx.now(), seen_from="assistant",
        from_self=False, place=Place(id="project-group", kind="group", title="项目群"),
        sender=Sender(account="junior-qq", display_name="学弟"), content=[Content(type="text", text="GPU 进展")])
    event = (await ctx.inbox.accept("sim_qq", [raw]))[0]
    assert ctx.store.batches.require(event.bat_id).status == "open"
    ctx.clock_offset_s += 2
    await ctx.switchboard.tick()
    batch = ctx.store.batches.require(event.bat_id)
    assert batch.status == "closed" and batch.close_reason == "window"
    assert batch.config_version == ctx.config.version
