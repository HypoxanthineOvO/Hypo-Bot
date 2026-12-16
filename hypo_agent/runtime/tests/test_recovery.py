import asyncio
from datetime import timedelta

import pytest
from hypo_agent.schema import AgentError, SessionCursor
from hypo_agent.runtime.tests.test_contract import runtime, delivery, settled


@pytest.mark.asyncio
async def test_unavailable_stays_queued_then_recovers(ctx, runtime):
    node = ctx.nodes.director()
    item = delivery(ctx, node)
    original = runtime.ensure
    async def unavailable(*args):
        raise AgentError("unavailable", "假底座暂时不可用", True)
    runtime.ensure = unavailable
    await runtime.deliver(item)
    await runtime.workers[node.id]
    assert ctx.store.deliveries.require(item.id).status == "queued"
    assert not ctx.store.sends.list()
    runtime.ensure = original
    assert (await settled(ctx, runtime, item)).status == "finished"


@pytest.mark.asyncio
async def test_submitted_is_queried_before_resubmission(ctx, runtime):
    node = ctx.nodes.director()
    item = delivery(ctx, node)
    ref = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    node.session_ref = ref
    ctx.store.nodes.put(node)
    item.status, item.submitted_at = "submitted", ctx.now()
    ctx.store.deliveries.put(item)
    await runtime.submit(ref, item)
    calls = []
    original = runtime.has_delivery
    async def queried(*args):
        calls.append("query")
        return await original(*args)
    async def should_not_submit(*args):
        raise AssertionError("已经处理过的派送不能重交")
    runtime.has_delivery, runtime.submit = queried, should_not_submit
    assert (await settled(ctx, runtime, item)).status == "finished"
    assert calls == ["query"]


@pytest.mark.parametrize("reported_state", ["finished", "running"])
async def test_expired_submission_consumes_available_result_before_timing_out(ctx, runtime, reported_state):
    node = ctx.nodes.director()
    item = delivery(ctx, node)
    ref = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    node.session_ref = ref
    ctx.store.nodes.put(node)
    item.status, item.submitted_at = "submitted", ctx.now() - timedelta(hours=1)
    ctx.store.deliveries.put(item)
    await runtime.submit(ref, item)
    consume = runtime._consume
    calls = []

    async def read(*args):
        await asyncio.sleep(0)
        calls.append(args)
        return await consume(*args)

    async def report(*args):
        return reported_state

    runtime.has_delivery = report
    runtime._consume = read
    await runtime._execute(item)
    assert ctx.store.deliveries.require(item.id).status == "finished"
    assert calls == [(ref, node.id)]


@pytest.mark.asyncio
async def test_missing_session_rebuilds_pending_delivery(ctx, runtime):
    node = ctx.nodes.director()
    ref = await runtime.ensure(node, ctx.nodes.bootstrap(node))
    node.session_ref = ref
    ctx.store.nodes.put(node)
    runtime.test_fake.set_mode("missing")
    item = delivery(ctx, node)
    item.status, item.submitted_at = "submitted", ctx.now()
    ctx.store.deliveries.put(item)
    assert (await settled(ctx, runtime, item)).status == "finished"
    assert ctx.store.nodes.require(node.id).session_ref != ref


async def test_ensure_failure_records_reason_then_times_out_from_first_queue(ctx, runtime, monkeypatch):
    node = ctx.nodes.director()
    item = delivery(ctx, node)
    ctx.config.current.runtime.delivery_timeout_s = 2

    async def unavailable(*_):
        raise AgentError("unavailable", "测试会话创建失败", True)

    monkeypatch.setattr(runtime, "ensure", unavailable)
    await runtime.deliver(item)
    await runtime.workers[node.id]
    queued = ctx.store.deliveries.require(item.id)
    assert queued.status == "queued" and queued.attempts == 0
    assert queued.last_error.message == "测试会话创建失败"
    assert any(entry.detail.get("error", {}).get("message") == queued.last_error.message
               for entry in ctx.store.journal.list(trace_id=item.trace_id, outcome="failed"))
    ctx.clock_offset_s += 9
    assert (saved := await settled(ctx, runtime, item)).status == "failed"
    assert saved.last_error.code == "timeout"
