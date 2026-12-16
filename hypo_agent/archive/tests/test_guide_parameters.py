import pytest
from hypo_agent.schema import AgentError, ArchiveWriteArgs
from hypo_agent.schema.guide_parameters import GuideParameters


@pytest.mark.asyncio
async def test_parameters_merge_and_partial_session_override(ctx, guide_case):
    director, old, args = guide_case
    old.parameters = GuideParameters(followup={"cross_conversation_merge": True, "merge_window_minutes": 30})
    old.summary = "旧摘要"
    ctx.store.guides.put(old)
    args = ArchiveWriteArgs(kind="guide", source_refs=args.source_refs, data={"id": old.id,
        "summary": "新摘要", "parameters": {"followup": {"merge_window_minutes": 45}}})
    result = await ctx.archive.write(args, director.id, "system", notify=False)
    assert result.status == "applied" and not ctx.store.asks.list()
    current = ctx.store.guides.require(old.id)
    assert current.body == old.body and current.summary == "新摘要"
    assert current.parameters.followup.cross_conversation_merge is True
    assert current.parameters.followup.merge_window_minutes == 45
    guide = next(g for g in ctx.nodes.bootstrap(director).guides if old.id in g)
    assert current.body in guide and '"merge_window_minutes":45' in guide


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [0, "30", True])
async def test_invalid_parameter_does_not_create_ask(ctx, guide_case, value):
    director, old, args = guide_case
    args.data["parameters"] = {"followup": {"merge_window_minutes": value}}
    with pytest.raises(AgentError):
        await ctx.archive.write(args, director.id, "system", notify=False)
    assert ctx.store.guides.require(old.id) == old and not ctx.store.asks.list()
