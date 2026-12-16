import asyncio
from unittest.mock import AsyncMock
from hypo_agent.schema import RawEvent, Place, Sender, Content, new_id


def mock_effects(ctx):
    async def deliver(delivery):
        return delivery
    async def submit(request):
        ctx.store.sends.put(request)
        return request
    ctx.runtime.deliver = AsyncMock(side_effect=deliver)
    ctx.gate.submit = AsyncMock(side_effect=submit)
    ctx.gate.notify_owner = AsyncMock()


async def accept(ctx, *, text="GPU 进展", place="project-group", kind="group",
                 account="junior-qq", channel="sim_qq", mention=False, from_self=False):
    raw = RawEvent(dedup_key=f"{channel}:{new_id('evt')}", occurred_at=ctx.now(),
        seen_from="assistant", from_self=from_self, place=Place(id=place, kind=kind, title="测试场所"),
        sender=Sender(account=account, display_name="测试发言人"),
        content=[Content(type="text", text=text)], mentions_assistant=mention)
    event = (await ctx.inbox.accept(channel, [raw]))[0]
    batch = ctx.store.batches.require(event.bat_id)
    if batch.status == "open":
        ctx.switchboard.close(batch, "window")
    return ctx.store.batches.require(batch.id)


async def pump(ctx, batch):
    await ctx.switchboard.process(batch)
    await asyncio.gather(*ctx.switchboard.tasks.values())
    return ctx.store.batches.require(batch.id)
