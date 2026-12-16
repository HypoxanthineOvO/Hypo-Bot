from unittest.mock import AsyncMock

import pytest

from hypo_agent.schema import AgentError, ArchiveWriteArgs, guide_scopes
from hypo_agent.tools import Tools
from hypo_agent.tools.mcp_schema import archive_write_input
from hypo_agent.tools.tests.guide_support import guide_proposal
from hypo_agent.tools.tests.test_intent_recovery import Interrupted


@pytest.mark.parametrize("nested", [False, True])
async def test_guide_tool_writes_dynamic_scopes_and_legacy_field(ctx, guide_proposal, nested):
    from jsonschema import Draft202012Validator

    node, _, invocation, _ = guide_proposal
    scopes = ["place:qq:test-group", "tag:AI", "person:ps_test"]
    invocation.arguments["data"] = {"title": "群聊规则", "body": "先核对群里的原话"}
    target = invocation.arguments["data"] if nested else invocation.arguments
    target["scopes"] = scopes
    Draft202012Validator(archive_write_input(ArchiveWriteArgs)).validate(invocation.arguments)
    result = await ctx.tools.invoke(node.id, invocation)
    assert result["status"] == "applied"
    guide = ctx.store.guides.require(result["id"])
    assert guide.scopes == scopes
    assert guide.applies_to == scopes[0]
    assert guide_scopes(guide) == ("place:qq:test-group", "tag:ai", "person:ps_test")
    assert not [d for d in ctx.store.deliveries.list() if (d.facts or {}).get("type") == "guide_updated"]


async def test_guide_scopes_update_can_keep_or_replace_the_legacy_fallback(ctx, guide_proposal):
    node, _, invocation, _ = guide_proposal
    refs = invocation.arguments["source_refs"]
    result = await ctx.archive.write(ArchiveWriteArgs(kind="guide", source_refs=refs,
        data={"body": "多层规则", "applies_to": node.id}, scopes=["tag:AI"]), node.id, "system", notify=False)
    stored = ctx.store.guides.require(result.id)
    assert stored.applies_to == node.id and guide_scopes(stored) == ("tag:ai",)
    await ctx.archive.write(ArchiveWriteArgs(kind="guide", source_refs=refs,
        data={"id": stored.id}, scopes=["person:ps_test"]), node.id, "system", notify=False)
    stored = ctx.store.guides.require(stored.id)
    assert stored.applies_to == "person:ps_test" and stored.scopes == ["person:ps_test"]
    await ctx.archive.write(ArchiveWriteArgs(kind="guide", source_refs=refs,
        data={"id": stored.id, "applies_to": node.id}, scopes=[]), node.id, "system", notify=False)
    stored = ctx.store.guides.require(stored.id)
    assert stored.scopes == [] and guide_scopes(stored) == (f"node:{node.id}",)
    notes = [d for d in ctx.store.deliveries.list() if (d.facts or {}).get("type") == "guide_updated"]
    assert [d.node_id for d in notes] == [node.id]


async def test_guide_write_notifies_only_after_commit(ctx, guide_proposal, monkeypatch):
    node, _, invocation, old = guide_proposal

    async def deliver(note):
        assert ctx.store.depth == 0
        assert ctx.store.db.execute("SELECT 1 FROM tool_results").fetchone()
        assert note.facts["type"] == "guide_updated"
        assert note.facts["guide"] == ctx.store.guides.require(old.id).model_dump(mode="json")

    notify = AsyncMock(side_effect=deliver)
    monkeypatch.setattr(ctx.runtime, "deliver", notify)
    result = await ctx.tools.invoke(node.id, invocation)
    assert result["status"] == "applied" and result.get("ask_id") is None
    assert (result["id"], result["version"]) == (old.id, old.version + 1)
    assert await Tools(ctx).invoke(node.id, invocation) == result
    assert ctx.store.guides.history(old.id) == [old]
    assert not ctx.store.asks.list()
    notify.assert_awaited_once()


async def test_guide_and_tool_result_roll_back_together(ctx, guide_proposal, monkeypatch):
    node, _, invocation, old = guide_proposal
    def interrupted(*args):
        raise Interrupted()

    with monkeypatch.context() as scoped:
        scoped.setattr(ctx.store, "save_tool_result", interrupted)
        with pytest.raises(Interrupted):
            await ctx.tools.invoke(node.id, invocation)
    assert ctx.store.guides.require(old.id) == old
    assert ctx.store.guides.history(old.id) == []
    assert not ctx.store.asks.list()
    result = await Tools(ctx).invoke(node.id, invocation)
    assert result["status"] == "applied" and result["version"] == old.version + 1


async def test_guide_replay_recovers_existing_write_and_interrupted_note(ctx, guide_proposal, monkeypatch):
    node, _, invocation, old = guide_proposal
    send = AsyncMock(side_effect=[Interrupted(), None])
    monkeypatch.setattr(ctx.runtime, "deliver", send)
    with pytest.raises(Interrupted):
        await ctx.tools.invoke(node.id, invocation)
    current = ctx.store.guides.require(old.id)
    ctx.store.db.execute("DELETE FROM tool_results")
    result = await Tools(ctx).invoke(node.id, invocation)
    assert result["id"] == current.id and result["version"] == current.version == old.version + 1
    assert ctx.store.guides.history(old.id) == [old]
    assert [call.args[0].id for call in send.await_args_list] == [send.await_args.args[0].id] * 2
    assert not ctx.store.asks.list()


@pytest.mark.parametrize("chat,refs,code", [(True, ["qt_owner_original"], "forbidden"),
                                           (False, [], "invalid_request")])
async def test_guide_write_keeps_speaker_permission_and_source_requirement(ctx, guide_proposal, chat, refs, code):
    node, _, invocation, old = guide_proposal
    if chat:
        node.kind = "chat"
        ctx.store.nodes.put(node)
    invocation.arguments["source_refs"] = refs
    with pytest.raises(AgentError) as error:
        await ctx.tools.invoke(node.id, invocation)
    assert error.value.error.code == code
    assert ctx.store.guides.require(old.id) == old
    assert not ctx.store.asks.list()
