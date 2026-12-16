import pytest
from hypo_agent.schema import BatchDetail
from hypo_agent.switchboard import build
from .test_rhythm import message, rhythm


@pytest.mark.asyncio
async def test_batch_detail_counts_and_close_reason_use_frozen_rhythm(ctx):
    rhythm(ctx, window_s=5, max_size=10, max_wait_s=30, cooldown_s=20)
    first = await message(ctx, "detail-first")
    second = await message(ctx, "detail-second")
    assert first.bat_id == second.bat_id
    batch = ctx.store.batches.require(first.bat_id)
    before = BatchDetail.model_validate(ctx.switchboard.batch_detail(batch))
    assert before.event_count == 2 and before.close_reason is None
    assert before.rhythm.window_s == 5 and not before.rhythm.cooldown_applied
    rhythm(ctx, window_s=20, max_size=15, max_wait_s=100, cooldown_s=60)
    ctx.switchboard = build(ctx)
    ctx.clock_offset_s += 5.1
    await ctx.switchboard.tick()
    batch = ctx.store.batches.require(batch.id)
    after = BatchDetail.model_validate(ctx.switchboard.batch_detail(batch))
    assert after.rhythm == before.rhythm and after.close_reason == "window"
    entry = ctx.store.journal.list(trace_id=batch.id, module="B5")[-1]
    assert BatchDetail.model_validate(entry.detail) == after


@pytest.mark.asyncio
async def test_cooldown_in_detail_is_actual_doubled_window_and_survives_restart(ctx):
    rhythm(ctx, window_s=5, max_size=10, max_wait_s=100, cooldown_s=30)
    await message(ctx, "detail-assistant", own=True)
    event = await message(ctx, "detail-after-assistant")
    ctx.switchboard = build(ctx)
    batch = ctx.store.batches.require(event.bat_id)
    detail = BatchDetail.model_validate(ctx.switchboard.batch_detail(batch))
    assert detail.rhythm.cooldown_applied and detail.rhythm.window_s == 10
    ctx.switchboard.close(batch, "mention")
    closed = ctx.store.batches.require(batch.id)
    entry = ctx.store.journal.list(trace_id=batch.id, module="B5")[-1]
    assert BatchDetail.model_validate(entry.detail).rhythm == detail.rhythm
    assert ctx.switchboard.batch_detail(closed)["close_reason"] == "mention"


@pytest.mark.asyncio
@pytest.mark.parametrize("single", [True, False])
async def test_batch_detail_instant_close_and_max_size(ctx, single):
    rhythm(ctx, max_size=1)
    event = await message(ctx, f"detail-immediate-{single}", kind="direct" if single else "group")
    detail = BatchDetail.model_validate(ctx.switchboard.batch_detail(ctx.store.batches.require(event.bat_id)))
    assert detail.event_count == 1
    assert detail.close_reason == ("single" if single else "max_size")
    assert detail.rhythm.max_size == 1


@pytest.mark.asyncio
async def test_legacy_open_batch_does_not_invent_missing_cooldown_state(ctx):
    import json
    event = await message(ctx, "detail-legacy")
    batch = ctx.store.batches.require(event.bat_id)
    old = ctx.switchboard.batch_rhythm(batch)
    old.pop("cooldown_applied")
    ctx.store.db.execute("UPDATE meta SET value=? WHERE key=?", (json.dumps(old), f"rhythm:{batch.id}"))
    detail = BatchDetail.model_validate(ctx.switchboard.batch_detail(batch))
    assert detail.event_count == 1 and detail.rhythm is None
    assert detail.error and "未记录冷却" in detail.error.message
