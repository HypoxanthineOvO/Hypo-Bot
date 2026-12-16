import asyncio
from unittest.mock import AsyncMock
import pytest
from hypo_agent.switchboard import processing
from hypo_agent.switchboard import build
from hypo_agent.switchboard.state import load
from .helpers import accept, mock_effects, pump


def failures(ctx, batch, module="B2"):
    return [j for j in ctx.store.journal.list(trace_id=batch.id)
            if j.module == module and j.outcome == "failed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("retries", [0, 2])
async def test_waiting_probes_are_silent_bounded_and_survive_restart(ctx, retries):
    mock_effects(ctx)
    ctx.config.current.runtime.retries = retries
    ctx.config.current.runtime.retry_interval_s = 0
    ctx.judge.set_available(False)
    original = ctx.judge.judge_many
    ctx.judge.judge_many = AsyncMock(side_effect=original)
    batch = await pump(ctx, await accept(ctx))
    assert batch.status == "waiting_judge"
    rows = failures(ctx, batch)
    assert len(rows) == 4 * (retries + 1)
    assert len({j.at for j in rows}) == retries + 1
    waits = failures(ctx, batch, "B4")
    assert len(waits) == 1 and waits[0].detail["rule_number"] == 7
    attempts = ctx.judge.judge_many.call_count
    assert attempts == retries + 1
    for cycle in range(500):
        ctx.clock_offset_s += .1
        if cycle == 250:
            ctx.switchboard = build(ctx)
        batch = await pump(ctx, batch)
    assert batch.status == "waiting_judge"
    assert len(failures(ctx, batch)) == 4 * (retries + 1)
    assert attempts < ctx.judge.judge_many.call_count <= attempts + 6
    due = load(ctx, f"retry:{batch.id}")
    ctx.judge.set_available(True)
    ctx.clock_offset_s += max(0, due - ctx.now().timestamp()) + .1
    recovered = await pump(ctx, batch)
    assert recovered.status == "routed"
    assert len(failures(ctx, batch)) == 4 * (retries + 1)
    assert any(j.module == "B2" and j.outcome == "ok" for j in ctx.store.journal.list(trace_id=batch.id))


@pytest.mark.asyncio
async def test_ownership_probes_are_also_silent(ctx):
    mock_effects(ctx)
    ctx.config.current.runtime.retry_interval_s = 0
    original = ctx.judge.judge
    async def judge(question, inputs):
        if question == "owner_node":
            ctx.judge.set_available(False)
        return await original(question, inputs)
    ctx.judge.judge = judge
    batch = await pump(ctx, await accept(ctx, place="unbound-group"))
    assert batch.stage == "B2" and batch.status == "waiting_judge"
    expected = ctx.config.current.runtime.retries + 1
    assert not failures(ctx, batch) and len(failures(ctx, batch, "B3")) == expected
    for _ in range(6):
        ctx.clock_offset_s += 30
        batch = await pump(ctx, batch)
    assert len(failures(ctx, batch, "B3")) == expected
    ctx.judge.judge = original
    ctx.judge.set_available(True)
    ctx.clock_offset_s += 31
    assert (await pump(ctx, batch)).status == "routed"


@pytest.mark.asyncio
async def test_recovery_limits_actual_processing_to_four_places(ctx, monkeypatch):
    mock_effects(ctx)
    ctx.config.current.runtime.retries = 0
    ctx.judge.set_available(False)
    batches = [await pump(ctx, await accept(ctx, place=f"recovery-{i}")) for i in range(10)]
    assert all(batch.status == "waiting_judge" for batch in batches)
    pipeline = processing.pipeline
    active = peak = 0
    first_four, release = asyncio.Event(), asyncio.Event()

    async def measure(*args):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 4:
            first_four.set()
        try:
            await release.wait()
            await pipeline(*args)
        finally:
            active -= 1

    monkeypatch.setattr(processing, "pipeline", measure)
    ctx.judge.set_available(True)
    recovery, = ctx.judge.recovery_tasks
    try:
        await asyncio.wait_for(first_four.wait(), 1)
        assert active == peak == 4
        ctx.judge.signal_recovery()
        assert ctx.judge.recovery_tasks == {recovery}
    finally:
        release.set()
        await asyncio.wait_for(recovery, 1)
    assert peak == 4 and all(ctx.store.batches.require(batch.id).status == "routed" for batch in batches)
