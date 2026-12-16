import pytest
from hypo_agent.schema import AgentError, ArchiveSearchArgs, ArchiveWriteArgs, new_id


@pytest.mark.asyncio
async def test_new_guide_and_stable_write_replay(ctx, guide_case):
    director, old, args = guide_case
    args.data.pop("id")
    ask_id = new_id("ask")
    with ctx.store.transaction():
        first = await ctx.archive.write(args, director.id, "system", ask_id=ask_id, notify=False)
    assert ctx.store.guides.require(first.id).version == 1
    found = (await ctx.archive.search(ArchiveSearchArgs(query=args.data["body"]), director.id)).items
    assert [item.id for item in found] == [first.id]
    again = await ctx.archive.write(args, director.id, "system", ask_id=ask_id, notify=False)
    assert again == first and first.status == "applied" and not ctx.store.asks.list()
    changed = args.model_copy(update={"data": {**args.data, "body": "不同的请求"}})
    with pytest.raises(AgentError, match="提议不一致"):
        await ctx.archive.write(changed, director.id, "system", ask_id=ask_id, notify=False)


@pytest.mark.asyncio
async def test_outdated_legacy_proposal_never_overwrites_new_version(ctx, guide_case, legacy_guide):
    director, old, args = guide_case
    first = await legacy_guide(director, old, args)
    second_args = args.model_copy(update={"data": {**args.data, "body": "更早批准的另一版本"}})
    await ctx.archive.write(second_args, director.id, "system", notify=False)
    await ctx.gate.answer(first.ask_id, "同意", None, "console")
    assert ctx.store.guides.require(old.id).body == second_args.data["body"]
    assert len(ctx.store.guides.history(old.id)) == 1
    notes = [d for d in ctx.store.deliveries.list() if (d.facts or {}).get("type") == "guide_update_rejected"]
    assert len(notes) == 1 and notes[0].node_id == director.id
    with pytest.raises(AgentError, match="这次修改没有生效"):
        await ctx.archive.write(args, director.id, "system", ask_id=first.ask_id, notify=False)


@pytest.mark.asyncio
async def test_note_enqueue_failure_retries_without_version_change(ctx, guide_case):
    director, old, args = guide_case
    director.session_ref = "active_test_session"
    ctx.store.nodes.put(director)
    ask_id = new_id("ask")
    ctx.runtime.deliver.side_effect = RuntimeError("模拟入队中断")
    with pytest.raises(RuntimeError):
        await ctx.archive.write(args, director.id, "system", ask_id=ask_id)
    assert ctx.store.guides.require(old.id).version == old.version + 1
    ctx.runtime.deliver.side_effect = lambda note: note
    await ctx.archive.write(args, director.id, "system", ask_id=ask_id)
    assert ctx.store.guides.require(old.id).version == old.version + 1
    assert len(ctx.store.guides.history(old.id)) == 1
    notes = [d for d in ctx.store.deliveries.list() if (d.facts or {}).get("type") == "guide_updated"]
    assert len(notes) == 1
