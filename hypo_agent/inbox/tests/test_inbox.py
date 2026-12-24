import pytest
from hypo_agent.schema import RawEvent, Place, Sender, Content, RawContent, AgentError


def raw(ctx, key="sim_qq:one", account="junior-qq", from_self=False):
    return RawEvent(dedup_key=key, occurred_at=ctx.now(), seen_from="assistant", from_self=from_self,
        place=Place(id="project-group", kind="group", title="项目群"),
        sender=Sender(account=account, display_name="学弟"), content=[Content(type="text", text="GPU 进展")])


@pytest.mark.asyncio
async def test_inbox_event_batch_atomic_dedup(ctx):
    event = raw(ctx)
    first = (await ctx.inbox.accept("sim_qq", [event]))[0]
    assert (await ctx.inbox.accept("sim_qq", [event]))[0] == first
    batch = ctx.store.batches.require(first.bat_id)
    assert batch.event_ids == [first.id]
    assert ctx.store.events.list(kind="message") == [first]
    checkin, = ctx.store.events.list(kind="system")
    assert checkin.payload["type"] == "group_onboarding"
    with pytest.raises(AgentError) as error:
        await ctx.inbox.accept("sim_qq", [event.model_copy(update={
            "mentions_assistant": True, "content": [Content(type="text", text="内容被改写")],
        })])
    assert error.value.error.code == "duplicate"
    ignored = (await ctx.inbox.accept("sim_qq", [raw(ctx, "sim_qq:self", "assistant-qq", True)]))[0]
    assert ignored.disposition == "ignored"
    assert ctx.store.batches.require(ignored.bat_id).status == "done"


@pytest.mark.asyncio
async def test_group_onboarding_skips_passive_system_events(ctx):
    system_notice = raw(ctx, "sim_qq:join-notice", "system", False).model_copy(update={
        "passive_system": True,
        "content": [RawContent(type="text", text="你已加入群聊")],
    })
    await ctx.inbox.accept("sim_qq", [system_notice])
    assert ctx.store.db.execute(
        "SELECT 1 FROM meta WHERE key=?", ("group_onboarded:sim_qq:project-group",)
    ).fetchone() is None
    assert ctx.store.events.list(kind="system") == []

    # A subsequent real group message still triggers onboarding once.
    await ctx.inbox.accept("sim_qq", [raw(ctx, "sim_qq:real-msg", "junior-qq", False)])
    assert ctx.store.db.execute(
        "SELECT 1 FROM meta WHERE key=?", ("group_onboarded:sim_qq:project-group",)
    ).fetchone() is not None
    checkin, = ctx.store.events.list(kind="system")
    assert checkin.payload["type"] == "group_onboarding"
