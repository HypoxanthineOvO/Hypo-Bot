from datetime import timedelta
import pytest
from hypo_agent.console.architecture import architecture
from hypo_agent.console.health import overview


@pytest.mark.asyncio
async def test_shared_processing_count_excludes_skipped_records(ctx):
    old = ctx.entry('system', 'A2', 'lookup', '之前的跳过', outcome='skipped')
    old.at -= timedelta(days=2)
    ctx.store.journal.put(old)
    for _ in range(20):
        ctx.log('system', 'A2', 'lookup', '没有语音，跳过', outcome='skipped')
    assert ctx.config.current.transcribe.endpoint is None
    before = next(item for item in (await overview(ctx)).modules if item.id == 'A2')
    assert before.processed == 0 and before.failures == 0 and before.skipped == 20
    for outcome in ('ok', 'blocked', 'failed'):
        ctx.log('system', 'A2', 'lookup', '一次实际处理', outcome=outcome)
    health = next(item for item in (await overview(ctx)).modules if item.id == 'A2')
    diagram = next(item for item in architecture(ctx).modules if item.id == 'A2')
    assert health.processed == 3 and health.failures == 1 and health.skipped == 20
    assert health.processed + health.skipped == 23
    assert diagram.health.skipped == 20 and diagram.health.processed == 3
    assert health == diagram.health


@pytest.mark.asyncio
async def test_b3_outage_without_backlog_and_recovery_match_both_views(ctx):
    for module in ('B2', 'B3'):
        ctx.log('system', module, 'judge', '前一次判断成功')
    ctx.judge.set_available(False)
    health = {item.id: item for item in (await overview(ctx)).modules}
    diagram = {item.id: item.health for item in architecture(ctx).modules}
    assert not health['B2'].ok and not health['B3'].ok
    assert health['B3'].detail == '判断器不可用：需要判断归属的消息会等补判，固定归某个部门的群不受影响'
    assert health['B3'] == diagram['B3']
    ctx.judge.set_available(True)
    recovered = {item.id: item for item in (await overview(ctx)).modules}
    assert recovered['B2'].ok and recovered['B3'].ok
    assert recovered['B3'].detail == ''


def test_none_implementations_explain_missing_capability_and_real_stays_empty(ctx):
    modules = {item.id: item for item in architecture(ctx).modules}
    assert modules['A2'].impl == 'none'
    assert modules['A2'].impl_detail == '没有配置转写插件，语音消息不会被转成文字'
    assert '派临时执行者' in modules['D2'].impl_detail
    assert '以秘书口吻主动接话' in modules['D3'].impl_detail
    assert '整理档案' in modules['F7'].impl_detail
    assert '把活派到别的机器' in modules['X2'].impl_detail
    assert all(item.impl_detail for item in modules.values() if item.impl == 'none')
    assert all(item.impl_detail == '' for item in modules.values() if item.impl == 'real')
    assert all(item.impl_detail for item in modules.values() if item.impl == 'fake')
