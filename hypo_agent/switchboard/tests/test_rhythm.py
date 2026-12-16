import pytest
from hypo_agent.schema import RawEvent, Place, Sender, Content
from hypo_agent.switchboard import build


async def message(ctx, key, *, kind="group", mention=False, own=False):
    raw = RawEvent(dedup_key=f"sim_qq:{key}", occurred_at=ctx.now(), seen_from="assistant",
        from_self=own, place=Place(id="project-group", kind=kind, title="项目群"),
        sender=Sender(account="junior-qq", display_name="学弟"),
        content=[Content(type="text", text="GPU 进展")], mentions_assistant=mention)
    return (await ctx.inbox.accept("sim_qq", [raw]))[0]


def rhythm(ctx, **changes):
    place = ctx.store.places.require("sim_qq:project-group")
    place.rhythm = (place.rhythm or ctx.config.current.routing.rhythm).model_copy(update=changes)
    ctx.store.places.put(place)


@pytest.mark.asyncio
async def test_singles_and_mention_flush(ctx):
    first = await message(ctx, "first")
    mention = await message(ctx, "mention", mention=True)
    assert ctx.store.batches.require(first.bat_id).close_reason == "mention"
    assert ctx.store.batches.require(mention.bat_id).event_ids == [mention.id]
    direct = await message(ctx, "direct", kind="direct")
    assert ctx.store.batches.require(direct.bat_id).close_reason == "single"
    internal = await ctx.inbox.internal("timer", "test:timer", {"to": "director", "type": "note"})
    assert ctx.store.batches.require(internal.bat_id).close_reason == "single"


@pytest.mark.asyncio
async def test_max_size_and_wait(ctx):
    rhythm(ctx, max_size=2, max_wait_s=10, window_s=8)
    first = await message(ctx, "one")
    second = await message(ctx, "two")
    assert first.bat_id == second.bat_id
    assert ctx.store.batches.require(first.bat_id).close_reason == "max_size"
    third = await message(ctx, "three")
    ctx.clock_offset_s += 6
    rhythm(ctx, max_size=10)
    # 开批时的上限不受中途场所修改影响；另一个批次检验最大等待。
    ctx.switchboard.close(ctx.store.batches.require(third.bat_id), "window")
    fourth = await message(ctx, "four")
    ctx.clock_offset_s += 6
    await message(ctx, "five")
    ctx.clock_offset_s += 4.1
    await ctx.switchboard.tick()
    assert ctx.store.batches.require(fourth.bat_id).close_reason == "max_wait"


@pytest.mark.asyncio
async def test_cooldown_and_restart_recalculate(ctx):
    rhythm(ctx, window_s=5, max_wait_s=100, cooldown_s=30)
    await message(ctx, "assistant", own=True)
    event = await message(ctx, "after-speech")
    ctx.clock_offset_s += 6
    ctx.switchboard = build(ctx)
    await ctx.switchboard.tick()
    assert ctx.store.batches.require(event.bat_id).status == "open"
    ctx.clock_offset_s += 4.1
    await ctx.switchboard.tick()
    assert ctx.store.batches.require(event.bat_id).close_reason == "window"


@pytest.mark.asyncio
async def test_missing_rhythm_uses_defaults(ctx):
    place = ctx.store.places.require("sim_qq:project-group")
    place.rhythm = None
    ctx.store.places.put(place)
    event = await message(ctx, "default")
    ctx.clock_offset_s += ctx.config.current.routing.rhythm.window_s + .1
    await ctx.switchboard.tick()
    assert ctx.store.batches.require(event.bat_id).status == "closed"


@pytest.mark.asyncio
async def test_batch_direct_merges_unless_default_or_mention(ctx):
    assert ctx.config.current.routing.rhythm.batch_direct is False
    # 默认关闭：连续私聊各自成批。
    d1 = await message(ctx, "d1", kind="direct")
    d2 = await message(ctx, "d2", kind="direct")
    assert d1.bat_id != d2.bat_id
    assert ctx.store.batches.require(d1.bat_id).close_reason == "single"

    # 开启 batch_direct：时间窗内的连续私聊合并成同一批，点名仍立刻切批。
    rhythm(ctx, window_s=5, max_wait_s=12, max_size=20, batch_direct=True)
    ctx.switchboard.close(ctx.store.batches.require(d2.bat_id), "window") if ctx.store.batches.require(d2.bat_id).status == "open" else None
    b1 = await message(ctx, "b1", kind="direct")
    ctx.clock_offset_s += 2
    b2 = await message(ctx, "b2", kind="direct")
    assert b1.bat_id == b2.bat_id
    assert ctx.store.batches.require(b1.bat_id).status == "open"

    b3 = await message(ctx, "b3", kind="direct", mention=True)
    assert ctx.store.batches.require(b1.bat_id).close_reason == "mention"
    assert b3.bat_id != b1.bat_id
    assert ctx.store.batches.require(b3.bat_id).event_ids == [b3.id]


async def test_qqbot_direct_burst_merges_and_routes_as_addressed(ctx):
    from adapters.qqbot.config import QQBotBinding
    from adapters.qqbot.mapping import to_raw_event
    from hypo_agent.switchboard.state import identify

    channel = next(c for c in ctx.config.current.channels.channels if c.id == "sim_qq")
    binding = QQBotBinding(channel_id=channel.id, allowed_users={"peer"})
    ctx.config.current.routing.rhythm.batch_direct = True
    for index in range(3):
        inbound = to_raw_event("C2C_MESSAGE_CREATE", {"id": f"msg-{index}", "content": "继续",
                               "author": {"user_openid": "peer"}}, channel, binding,
                               received_at=ctx.now().timestamp())
        assert inbound is not None and not inbound.event.mentions_assistant
        await ctx.inbox.accept(channel.id, [inbound.event])
    batch, = ctx.store.batches.list(status="open")
    assert len(batch.event_ids) == 3
    assert all(identify(ctx, ctx.store.events.require(event_id))[2] for event_id in batch.event_ids)
