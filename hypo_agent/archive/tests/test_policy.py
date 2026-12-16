import pytest
from pydantic import ValidationError
from hypo_agent.schema import (AgentError, ArchiveReadArgs, ArchiveSearchArgs,
    ArchiveWriteArgs, Label, NodeCard, ObjectCard, Quote, StateRef, new_id)


def chat_node(ctx, level):
    place = ctx.store.places.list()[0]
    place.audience_level = level
    ctx.store.places.put(place)
    node = NodeCard(id=new_id("nd"), name="测试发言人", kind="chat", scope="测试",
                    places=[place.place_key], state="active")
    ctx.store.nodes.put(node)
    return node


def test_source_refs_required():
    with pytest.raises(ValidationError):
        ArchiveWriteArgs(kind="object", data={}, source_refs=[])


@pytest.mark.asyncio
async def test_quote_labels_inherit_and_restrict(ctx):
    node = ctx.nodes.director()
    card = ObjectCard(id=new_id("obj"), type="account", title="付款账户背景", body="稳定背景",
        labels=[Label(info_class="money")], source_refs=["evt_source"], version=1,
        updated_at=ctx.now())
    ctx.store.objects.put(card)
    args = ArchiveWriteArgs(kind="quote", source_refs=["evt_source"], data={
        "speaker": ctx.owner().id, "text": "原话样例", "event_id": "evt_source", "attached_to": [card.id]})
    saved = await ctx.archive.write(args, node.id, "system")
    read = await ctx.archive.read(ArchiveReadArgs(id=saved.id), node.id)
    assert read.item.labels == card.labels
    chat = chat_node(ctx, 0)
    with pytest.raises(AgentError, match="可见等级"):
        await ctx.archive.read(ArchiveReadArgs(id=saved.id), chat.id)
    result = await ctx.archive.search(ArchiveSearchArgs(query="原话样例"), chat.id)
    assert result.items == []
    with pytest.raises(AgentError, match="不能修改"):
        await ctx.archive.write(args, chat.id, "system")


@pytest.mark.asyncio
async def test_patch_keeps_labels_and_audits_sources(ctx):
    card = ctx.store.objects.list()[0]
    result = await ctx.archive.write(ArchiveWriteArgs(kind="object", data={"id": card.id,
        "body": "新的稳定背景"}, source_refs=["evt_new"]), ctx.nodes.director().id, "system")
    assert result.version == card.version + 1
    assert ctx.store.objects.require(card.id).labels == card.labels
    assert ctx.store.objects.history(card.id) == [card]
    assert ctx.store.journal.list()[-1].detail["source_refs"] == ["evt_new"]


@pytest.mark.asyncio
async def test_changing_facts_only_references(ctx):
    with pytest.raises(AgentError, match="状态查询引用"):
        await ctx.archive.write(ArchiveWriteArgs(kind="object", data={"type": "payment"},
            source_refs=["evt_source"]), ctx.nodes.director().id, "system")
    ref = StateRef(id="payment-state", title="付款去哪查", capability_id="payments.records.query", args={})
    ctx.store.state_refs.put(ref)
    read = await ctx.archive.read(ArchiveReadArgs(id=ref.id), ctx.nodes.director().id)
    assert read.item.labels == [Label(info_class="money")]
    assert "value" not in read.item.data
