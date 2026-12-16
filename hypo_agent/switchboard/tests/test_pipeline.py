from unittest.mock import AsyncMock
import pytest
from hypo_agent.schema import AgentError
from hypo_agent.switchboard import build
from .helpers import accept, mock_effects, pump


@pytest.mark.asyncio
async def test_bound_skips_ownership_judge_and_identity_is_channel_specific(ctx):
    mock_effects(ctx)
    original = ctx.judge.judge
    ctx.judge.judge = AsyncMock(side_effect=original)
    batch = await pump(ctx, await accept(ctx))
    assert batch.status == "routed" and batch.tags.route.action == "direct"
    assert batch.tags.person.known and batch.tags.person.level == 2
    assert batch.tags.matter.category == "question" and batch.tags.matter.needs_action == .95
    assert not batch.tags.from_owner
    assert "owner_node" not in [call.args[0] for call in ctx.judge.judge.call_args_list]
    owner = ctx.owner()
    owner_account = owner.accounts[0]
    # 相同字符串出现在不同渠道不算本人，from_self 也不能冒充本人。
    stranger = await accept(ctx, place="unknown", kind="direct", account=owner_account.account,
                            channel="sim_qq", from_self=False)
    if owner_account.channel_id != "sim_qq":
        assert not (await pump(ctx, stranger)).tags.from_owner


@pytest.mark.asyncio
async def test_waiting_order_owner_bypass_and_resume(ctx):
    mock_effects(ctx)
    first, second = await accept(ctx), await accept(ctx)
    ctx.judge.set_available(False)
    assert (await pump(ctx, second)).id == second.id
    assert ctx.store.batches.require(first.id).status == "waiting_judge"
    assert ctx.store.batches.require(second.id).status == "closed"
    assert not ctx.store.deliveries.list()
    owner = await ctx.inbox.internal("system", "test:internal", {"to": "director", "type": "note"})
    assert (await pump(ctx, ctx.store.batches.require(owner.bat_id))).status == "routed"
    ctx.judge.set_available(True)
    ctx.clock_offset_s += 1
    ctx.switchboard = build(ctx)
    await pump(ctx, second)
    routed = [call.args[0].trace_id for call in ctx.runtime.deliver.call_args_list]
    assert routed[-2:] == [first.id, second.id]
    assert all(ctx.store.batches.require(id).status == "routed" for id in (first.id, second.id))


@pytest.mark.asyncio
async def test_restart_resumes_after_persisted_stage(ctx):
    mock_effects(ctx)
    first = await pump(ctx, await accept(ctx))
    first.status, first.stage = "closed", "B2"
    ctx.store.batches.put(first)
    ctx.switchboard = build(ctx)
    ctx.judge.judge = AsyncMock(side_effect=AssertionError("B2 不应再执行"))
    resumed = await pump(ctx, first)
    assert resumed.status == "routed"
    assert not ctx.judge.judge.called
    assert len(ctx.store.deliveries.list(trace_id=first.id)) == 1
