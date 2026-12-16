import pytest
from hypo_agent.schema import AgentError


@pytest.mark.asyncio
async def test_keyword_fixture_and_availability(ctx):
    result = await ctx.judge.judge("matter", {"text": "GPU 模拟器咋样了"})
    assert result.choice == "question" and result.confidence == .95
    ctx.judge.set_available(False)
    with pytest.raises(AgentError) as error:
        await ctx.judge.judge("matter", {"text": "测试"})
    assert error.value.error.code == "unavailable"
    ctx.judge.set_available(True)
    assert (await ctx.judge.judge("matter", {"text": "测试"})).choice == "chat"
