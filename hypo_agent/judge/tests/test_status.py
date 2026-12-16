import asyncio
from unittest.mock import AsyncMock
import httpx
import pytest
from hypo_agent.schema import AgentError, JudgeResult
from hypo_agent.judge.decisions import Decisions


@pytest.mark.asyncio
async def test_decisions_availability_tracks_latest_call(ctx):
    ctx.config.current.judges.implementation = "decisions"
    ctx.judge.decisions.judge_many = AsyncMock(side_effect=[
        AgentError("unavailable", "暂不可用", True), AgentError("invalid_request", "格式不符"),
        {"matter": JudgeResult(choice="task", confidence=.95, model="mock", latency_ms=1,
            scores=[{"option": o, "p": .95 if o == "task" else .0125}
                    for o in ctx.config.current.judges.questions["matter"].options])}])
    assert ctx.judge.available
    with pytest.raises(AgentError):
        await ctx.judge.judge("matter", {})
    assert not ctx.judge.available
    with pytest.raises(AgentError, match="判断器熔断冷却中") as cooling:
        await ctx.judge.judge("matter", {})
    assert cooling.value.error.retry_after_s > 0
    assert ctx.judge.decisions.judge_many.await_count == 1
    ctx.clock_offset_s += 6
    with pytest.raises(AgentError):
        await ctx.judge.judge("matter", {})
    assert ctx.judge.available
    assert ctx.judge._circuit().consecutive_failures == 0 and ctx.judge._circuit().circuit_open_until == 0
    await ctx.judge.judge("matter", {})
    assert ctx.judge.available
    with pytest.raises(AttributeError):
        ctx.judge.available = False


@pytest.mark.asyncio
async def test_only_one_probe_and_late_inflight_result_cannot_close_circuit(ctx):
    ctx.config.current.judges.implementation = "decisions"
    prior_started, prior_release = asyncio.Event(), asyncio.Event()
    probe_started, probe_release = asyncio.Event(), asyncio.Event()
    calls = []

    async def decide(ids, inputs, cfg):
        key = inputs["_trace_id"]
        calls.append(key)
        if key == "prior":
            prior_started.set()
            await prior_release.wait()
            raise AgentError("invalid_request", "较早的请求已返回")
        if key == "probe":
            probe_started.set()
            await probe_release.wait()
        error = AgentError("rate_limited", "模拟限流", True)
        error.error.retry_after_s = 12
        raise error

    ctx.judge.decisions.judge_many = decide
    prior = asyncio.create_task(ctx.judge.judge("matter", {"_trace_id": "prior"}))
    await asyncio.wait_for(prior_started.wait(), 1)
    with pytest.raises(AgentError, match="模拟限流"):
        await ctx.judge.judge("matter", {"_trace_id": "first_failure"})
    prior_release.set()
    with pytest.raises(AgentError, match="较早的请求已返回"):
        await prior
    assert not ctx.judge.available and ctx.judge._circuit().consecutive_failures == 1
    assert ctx.judge.cooldown_remaining() == pytest.approx(12, abs=.1)
    ctx.clock_offset_s += 13
    probe = asyncio.create_task(ctx.judge.judge("matter", {"_trace_id": "probe"}))
    await asyncio.wait_for(probe_started.wait(), 1)
    try:
        contenders = await asyncio.gather(
            *(ctx.judge.judge("matter", {"_trace_id": f"peer-{i}"}) for i in range(34)),
            return_exceptions=True,
        )
        assert all(isinstance(exc, AgentError) and exc.error.retry_after_s >= 5 for exc in contenders)
        assert calls == ["prior", "first_failure", "probe"]
        assert not ctx.store.journal.list(trace_id="peer-0")
    finally:
        probe_release.set()
        with pytest.raises(AgentError, match="模拟限流"):
            await probe
    assert not ctx.judge.available and ctx.judge._circuit().consecutive_failures == 2
    assert ctx.judge.cooldown_remaining() == pytest.approx(12, abs=.1)


@pytest.mark.asyncio
async def test_constructor_does_not_read_environment(monkeypatch):
    def unexpected(name, *args):
        raise AssertionError("构造时不该读取环境变量")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as http:
        monkeypatch.setattr("hypo_agent.judge.request.os.environ.get", unexpected)
        Decisions(http)
