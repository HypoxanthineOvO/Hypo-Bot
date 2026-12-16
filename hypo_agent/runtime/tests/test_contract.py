import asyncio
import pytest
from hypo_agent.schema import Delivery, ToolInvocation, AgentError, new_id


def delivery(ctx, node):
    return Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id,
                    events=[], expect="reply", reply_place="console:owner")


@pytest.fixture
async def runtime(ctx):
    ctx.runtime.test_fake = ctx.runtime.backend
    try:
        yield ctx.runtime
    finally:
        await ctx.runtime.stop()


async def settled(ctx, runtime, item):
    for _ in range(400):
        await runtime.run_once()
        saved = ctx.store.deliveries.require(item.id)
        if saved.status in ("finished", "failed"):
            return saved
        await asyncio.sleep(.01)
    raise AssertionError("派送没有结束")


@pytest.mark.asyncio
async def test_idempotent_submission(ctx, runtime):
    node = ctx.nodes.director()
    ref = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    item = delivery(ctx, node)
    await runtime.submit(ref, item)
    await runtime.submit(ref, item)
    events = [e async for e in runtime.events(ref, 0)]
    assert sum(e.type == "turn_end" for e in events) == 1


@pytest.mark.asyncio
async def test_resume_after_disconnect(ctx, runtime):
    node = ctx.nodes.director()
    item = delivery(ctx, node)
    ref = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    node.session_ref = ref
    ctx.store.nodes.put(node)
    item.status, item.submitted_at = "submitted", ctx.now()
    ctx.store.deliveries.put(item)
    await runtime.submit(ref, item)
    original = runtime.events
    async def interrupted(ref, after_seq):
        async for event in original(ref, after_seq):
            yield event
            raise ConnectionError("测试读取中断")
    runtime.events = interrupted
    with pytest.raises(ConnectionError):
        await runtime._consume(ref, node.id)
    assert ctx.store.session_cursors.require(ref).seq == 1
    # 重建核心侧运行器，依靠盘上的 submitted 与 cursor 接着读。
    from hypo_agent.runtime import Runtime
    restarted = Runtime(ctx)
    restarted.backend = runtime.backend
    ctx.runtime = restarted
    assert (await settled(ctx, restarted, item)).status == "finished"
    assert len(ctx.store.sends.list()) == 1
    calls = [e for e in ctx.store.journal.list() if e.action == "tool_call"]
    assert len(calls) == 1 and not calls[0].detail["duplicate"]


@pytest.mark.asyncio
async def test_duplicate_sequences(ctx, runtime):
    runtime.test_fake.set_mode("repeat")
    node = ctx.nodes.director()
    item = delivery(ctx, node)
    assert (await runtime.deliver(item)).status == "queued"
    assert (await settled(ctx, runtime, item)).status == "finished"
    assert len(ctx.store.sends.list()) == 1
    ref = ctx.store.nodes.require(node.id).session_ref
    assert ctx.store.session_cursors.require(ref).seq > 0
