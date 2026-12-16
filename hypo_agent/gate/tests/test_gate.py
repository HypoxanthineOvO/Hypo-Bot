import pytest
from hypo_agent.schema import SendRequest, OwnerTarget, SendContent, new_id


@pytest.mark.asyncio
async def test_nightly_send_is_deferred(ctx):
    request = SendRequest(id=new_id("snd"), trace_id="system", from_node="core",
        kind="notify_owner", target=OwnerTarget(owner_tier="nightly", topic="想法记录"),
        content=[SendContent(type="text", text="保存了一条想法")], content_hash="digest")
    result = await ctx.gate.submit(request)
    assert result.status == "deferred" and result.verdict.decision == "defer"
    assert ctx.store.digest.require(result.id).topic == "想法记录"
    assert not ctx.store.digest.require(result.id).sent_at
