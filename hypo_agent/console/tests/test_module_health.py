from datetime import datetime, timedelta, timezone

import pytest
from hypo_agent.console.health import RECENT_MODULE_SQL, module_health, overview
from hypo_agent.schema import Batch, new_id


def waiting_batch(ctx, stage):
    batch = Batch(id=new_id('bat'), event_ids=[], place_key='internal', opened_at=ctx.now(),
                  status='waiting_judge', stage=stage)
    ctx.store.batches.put(batch)
    return batch


def modules(result):
    return {module.id: module for module in result.modules}


def test_module_health_cold_query_is_indexed_and_compares_exact_instants(ctx):
    ctx.now = lambda: datetime(2026, 1, 3, 12, tzinfo=timezone.utc)
    cutoff = ctx.now() - timedelta(days=1)
    older = ctx.entry('system', 'A2', 'lookup', '旧记录', outcome='failed')
    older.at = cutoff - timedelta(days=5)
    db = ctx.store.db
    with ctx.store.transaction():
        db.executemany('INSERT INTO journal VALUES (?, ?)',
            ((f'old-{i}', older.model_dump_json()) for i in range(8000)))
    ahead = timezone(timedelta(hours=8))
    behind = timezone(-timedelta(hours=10))
    for at, outcome in ((cutoff.astimezone(ahead) - timedelta(microseconds=1), 'failed'),
                        (cutoff.astimezone(behind), 'failed'),
                        (cutoff.astimezone(ahead) + timedelta(seconds=1), 'skipped'),
                        (cutoff.astimezone(behind) + timedelta(seconds=2), 'ok')):
        entry = ctx.entry('system', 'A2', 'lookup', '边界测试', outcome=outcome)
        entry.at = at
        ctx.store.journal.put(entry)

    plan, = db.execute('EXPLAIN QUERY PLAN ' + RECENT_MODULE_SQL,
                       ('A2', '2026-01-01T12:00:00', '2026-01-02T11:59:59.999Z'))
    assert 'ix_journal_module_at (<expr>=? AND <expr>>?)' in plan[3]
    steps = []
    db.set_progress_handler(lambda: steps.append(1) or 0, 100)
    try:
        item, = module_health(ctx, {'A2': '语音转文字'})
    finally:
        db.set_progress_handler(None, 0)
    assert len(steps) < 10
    assert (item.processed, item.failures, item.skipped, item.ok) == (2, 1, 1, True)


@pytest.mark.asyncio
async def test_judge_outage_overrides_successful_last_log_without_new_logs(ctx):
    ctx.log('system', 'B2', 'judge', '之前判断成功')
    ctx.judge.set_available(False)
    for stage in ('B1', 'B2', 'B2'):
        waiting_batch(ctx, stage)
    journal_count = len(ctx.store.journal.list(limit=None))
    result = modules(await overview(ctx))
    assert result['B2'].ok is False and result['B2'].failures == 0
    assert result['B2'].detail == '判断器不可用，3 批在等补判'
    assert result['B3'].ok is False
    assert result['B3'].detail == '判断器不可用：需要判断归属的消息会等补判，固定归某个部门的群不受影响'
    await overview(ctx)
    assert len(ctx.store.journal.list(limit=None)) == journal_count


@pytest.mark.asyncio
async def test_judge_recovery_waits_for_backlog_then_clears_old_failure(ctx, monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr(ctx.switchboard, 'process', AsyncMock())
    batches = [waiting_batch(ctx, stage) for stage in ('B1', 'B2')]
    for module in ('B2', 'B3'):
        ctx.log('system', module, 'judge', '判断器不可用，这批先等着', outcome='failed')
    ctx.judge.set_available(True)
    result = modules(await overview(ctx))
    assert not result['B2'].ok and result['B2'].detail == '判断器已恢复，2 批在等补判'
    assert not result['B3'].ok
    for batch in batches:
        batch.status = 'done'
        ctx.store.batches.put(batch)
    result = modules(await overview(ctx))
    assert result['B2'].ok and result['B3'].ok
    assert result['B2'].detail == result['B3'].detail == ''
    assert result['B2'].failures == result['B3'].failures == 1


@pytest.mark.asyncio
async def test_judge_outage_marks_b2_and_b3_without_any_waiting_queue(ctx):
    ctx.judge.set_available(False)
    result = modules(await overview(ctx))
    assert not result['B2'].ok and result['B2'].detail == '判断器不可用，0 批在等补判'
    assert result['B3'].ok is False and '判断器不可用' in result['B3'].detail
    assert '固定归某个部门的群不受影响' in result['B3'].detail


@pytest.mark.asyncio
async def test_semantic_judge_failure_is_not_hidden_by_availability(ctx):
    ctx.log('system', 'B2', 'judge', '辨事结果不在类别表里', outcome='failed', detail={'code': 'invalid_request'})
    assert modules(await overview(ctx))['B2'].ok is False
