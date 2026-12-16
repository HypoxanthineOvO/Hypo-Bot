import pytest
from hypo_agent.schema import AgentError, ArchiveReadArgs


@pytest.mark.asyncio
async def test_guide_direct_write_versions_and_notes(ctx, guide_case):
    director, old, args = guide_case
    nodes = ctx.store.nodes.list()
    for node in nodes:
        node.session_ref = "test_session_" + node.id
        ctx.store.nodes.put(node)
    nodes[-1].state = "dormant"
    ctx.store.nodes.put(nodes[-1])
    ask_id = "ask_guide_effect"
    result = await ctx.archive.write(args, director.id, "system", ask_id=ask_id)
    assert result.status == "applied" and result.version == old.version + 1 and result.ask_id is None
    assert not ctx.store.asks.list()
    assert (await ctx.archive.read(ArchiveReadArgs(id=old.id), director.id)).item.data["body"] == args.data["body"]
    current = ctx.store.guides.require(old.id)
    assert current.body == args.data["body"] and current.source_refs == args.source_refs
    assert current.version == old.version + 1 and current.confirmed_at >= old.confirmed_at
    assert ctx.store.guides.history(old.id) == [old]
    notes = [d for d in ctx.store.deliveries.list() if (d.facts or {}).get("type") == "guide_updated"]
    assert {d.node_id for d in notes} == {n.id for n in nodes[:-1]}
    for note in notes:
        assert note.facts == {"type": "guide_updated", "guide": current.model_dump(mode="json")}
        assert note.person is None and note.reply_place is None and note.origin_dlv_id is None
    count = ctx.runtime.deliver.await_count
    assert await ctx.archive.write(args, director.id, "system", ask_id=ask_id) == result
    assert ctx.runtime.deliver.await_count == count
    assert ctx.store.guides.require(old.id) == current


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_legacy_guide_rejection_and_expiry(ctx, guide_case, legacy_guide, expired):
    director, old, args = guide_case
    result = await legacy_guide(director, old, args)
    if expired:
        ctx.clock_offset_s += ctx.config.current.gate.ask_ttl_s + 1
        await ctx.gate.expire(result.ask_id)
    else:
        await ctx.gate.answer(result.ask_id, "拒绝", None, "console")
    assert ctx.store.guides.require(old.id) == old
    assert ctx.store.guides.history(old.id) == []
    with pytest.raises(AgentError, match="这次修改没有被同意，没有生效"):
        await ctx.archive.write(args, director.id, "system", ask_id=result.ask_id, notify=False)


async def test_legacy_guide_approval_applies_once(ctx, guide_case, legacy_guide):
    director, old, args = guide_case
    pending = await legacy_guide(director, old, args)
    assert ctx.store.guides.require(old.id) == old
    await ctx.gate.answer(pending.ask_id, "同意", None, "console")
    await ctx.gate.answer(pending.ask_id, "同意", None, "console")
    replay = await ctx.archive.write(args, director.id, "system", ask_id=pending.ask_id)
    assert replay.status == "applied" and replay.ask_id == pending.ask_id
    assert ctx.store.guides.require(old.id).version == old.version + 1
    assert ctx.store.guides.history(old.id) == [old]
