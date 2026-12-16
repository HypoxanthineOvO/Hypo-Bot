import asyncio
from unittest.mock import AsyncMock
import pytest
from hypo_agent.fakes import FakeJudge
from hypo_agent.schema import AgentError
from hypo_agent.switchboard.state import load, save
from hypo_agent.switchboard.tests.helpers import accept, mock_effects, pump


async def routed(ctx, id):
    while ctx.store.batches.require(id).status != "routed":
        await asyncio.sleep(.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("implementation", ["fake", "fake_already_available", "decisions", "decisions_error_signal"])
async def test_recovery_signal_immediately_resumes_long_backoff(ctx, implementation):
    mock_effects(ctx)
    ctx.config.current.runtime.retries = 0
    ctx.config.current.runtime.retry_interval_s = 0
    ctx.config.current.judges.implementation = "fake" if implementation.startswith("fake") else "decisions"
    available = False
    signal_error = False
    if implementation.startswith("fake"):
        ctx.judge.set_available(False)
    else:
        fake = FakeJudge("fixtures/judge.yaml")
        async def decide(question, inputs, cfg):
            nonlocal signal_error
            if not available:
                raise AgentError("unavailable", "模拟离线", True)
            if signal_error:
                signal_error = False
                raise AgentError("invalid_request", "服务可连接但本次输入不符")
            return await fake.judge_many(question, inputs)
        ctx.judge.decisions.judge_many = AsyncMock(side_effect=decide)
    batch = await pump(ctx, await accept(ctx))
    assert batch.status == "waiting_judge"
    save(ctx, f"retry:{batch.id}", ctx.now().timestamp() + 30)
    save(ctx, f"judge_probes:{batch.id}:{batch.stage}", 5)
    if implementation.startswith("fake"):
        if implementation == "fake_already_available":
            ctx.judge._fake_available = True
        ctx.judge.set_available(True)
    else:
        available = True
        ctx.clock_offset_s += 6
        if implementation == "decisions_error_signal":
            signal_error = True
            with pytest.raises(AgentError):
                await ctx.judge.judge("matter", {"text": "GPU", "_trace_id": "bat_recovery_probe"})
        else:
            await ctx.judge.judge("matter", {"text": "GPU", "_trace_id": "bat_recovery_probe"})
    assert load(ctx, f"retry:{batch.id}") == 0
    assert load(ctx, f"judge_probes:{batch.id}:{batch.stage}") == 0
    # 没有 core 的后台循环，也没有手工 pump：恢复信号本身必须调度。
    await asyncio.wait_for(routed(ctx, batch.id), 1)
    await ctx.judge.stop()
    await ctx.switchboard.stop()


@pytest.mark.asyncio
async def test_stop_cancels_pending_recovery_task(ctx, monkeypatch):
    mock_effects(ctx)
    ctx.config.current.runtime.retries = 0
    ctx.judge.set_available(False)
    batch = await pump(ctx, await accept(ctx))
    assert batch.status == "waiting_judge"
    started = asyncio.Event()
    blocked = asyncio.Event()

    async def drain(place):
        assert place == batch.place_key
        started.set()
        await blocked.wait()

    monkeypatch.setattr(ctx.switchboard, "drain", AsyncMock(side_effect=drain))
    ctx.judge.set_available(True)
    tasks = list(ctx.judge.recovery_tasks)
    await asyncio.wait_for(started.wait(), 1)
    ctx.judge.set_available(True)
    assert list(ctx.judge.recovery_tasks) == tasks
    assert ctx.switchboard.drain.await_count == 1
    await ctx.judge.stop()
    assert tasks and all(t.cancelled() for t in tasks) and not ctx.judge.recovery_tasks
    await ctx.switchboard.stop()
