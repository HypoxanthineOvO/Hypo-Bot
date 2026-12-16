import asyncio

import pytest

from hypo_agent.schema import AgentError
from hypo_agent.runtime.tests.test_contract import delivery, settled


@pytest.mark.asyncio
async def test_retryable_submit_failure_does_not_spam_journal(ctx, monkeypatch):
    node = ctx.nodes.director()
    item = delivery(ctx, node)
    ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    node.session_ref = ref
    ctx.store.nodes.put(node)
    original_submit = ctx.runtime.submit
    calls = 0

    async def flaky_submit(session_ref, dlv):
        nonlocal calls
        calls += 1
        if calls <= 4:
            raise AgentError("unavailable", "会话底座暂时不可用", True)
        return await original_submit(session_ref, dlv)

    monkeypatch.setattr(ctx.runtime, "submit", flaky_submit)
    ctx.config.current.runtime.retry_interval_s = 0.01
    await ctx.runtime.deliver(item)
    for _ in range(4):
        if ctx.runtime.workers.get(node.id):
            await ctx.runtime.workers[node.id]
        await ctx.runtime.run_once()
    rows = [e for e in ctx.store.journal.list(trace_id=item.trace_id)
            if e.module == "D4" and e.action == "deliver"]
    submitted_ok = [e for e in rows if e.outcome == "ok" and e.detail.get("status") == "submitted"]
    waiting_fail = [e for e in rows if e.outcome == "failed" and "重交" in e.summary]
    assert len(submitted_ok) == 1
    assert len(waiting_fail) == 1
    assert (await settled(ctx, ctx.runtime, item)).status == "finished"
    assert ctx.store.deliveries.require(item.id).last_error is None


@pytest.mark.asyncio
async def test_monitor_survives_unexpected_exception(ctx, monkeypatch):
    calls = 0
    recovered = asyncio.Event()

    async def unstable_run_once():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient monitor error")
        recovered.set()

    monkeypatch.setattr(ctx.runtime, "run_once", unstable_run_once)
    ctx.config.current.runtime.retry_interval_s = 0.01
    await ctx.runtime.start()
    try:
        await asyncio.wait_for(recovered.wait(), timeout=2.0)
        assert calls >= 2
        assert not ctx.runtime.monitor.done()
    finally:
        await ctx.runtime.stop()


@pytest.mark.asyncio
async def test_run_once_poll_idle_controls_idle_session_consume(ctx, monkeypatch):
    node = ctx.nodes.director()
    node.session_ref = "idle-ref"
    ctx.store.nodes.put(node)
    consumed = []

    async def fake_consume(ref, node_id):
        consumed.append((ref, node_id))
        return 0

    monkeypatch.setattr(ctx.runtime, "_consume", fake_consume)
    await ctx.runtime.run_once(poll_idle=False)
    assert consumed == []
    await ctx.runtime.run_once()
    assert consumed == [("idle-ref", node.id)]
