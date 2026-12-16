import pytest
from hypo_agent.console.queries import traces
from hypo_agent.console.tests.test_display_fixes import internal_batch
from hypo_agent.schema import Ask, AskContext, Task, new_id


@pytest.mark.parametrize(('payload', 'dedup', 'expected'), [
    ({'type': 'digest', 'to': 'core'}, None, '晚间汇总到点'),
    ({'type': 'schedule', 'name': '晨间检查', 'to': 'director'}, None, '定时项到点：晨间检查'),
    ({'type': 'schedule', 'to': 'director'}, 'sched:daily-review:2026-11-18', '定时项到点：daily-review'),
])
def test_timer_summary_says_what_happened(ctx, payload, dedup, expected):
    batch = internal_batch(ctx, payload, dedup_key=dedup)
    ctx.log(batch.id, 'G1', 'accept', '定时到点', refs={'person_id': ctx.owner().id})
    item = traces(ctx).items[0]
    assert item.first_text == expected
    assert item.summary.startswith(expected + '；')
    assert item.person_names == [] and item.place_name == '系统内部'
    assert '系统在系统内部' not in item.summary


def test_expiry_uses_ask_short_code(ctx):
    ask = Ask(id=new_id('ask'), code=42, trace_id='system', from_node='core', question='要继续吗？',
        context=AskContext(who='你', where='控制台', quote='继续', guess='需要确认'),
        options=['同意', '拒绝'], urgency='now', expires_at=ctx.now())
    ctx.store.asks.put(ask)
    internal_batch(ctx, {'type': 'ask_expire', 'ask_id': ask.id, 'to': 'core'})
    item = traces(ctx).items[0]
    assert item.first_text == '请示 #42 到期没有答复'
    assert item.summary.startswith('请示 #42 到期没有答复；')
    assert ask.id not in item.summary


def test_overdue_task_uses_title(ctx):
    task = Task(id=new_id('tsk'), trace_id='system', owner_node=ctx.nodes.director().id,
        title='整理实验结论', brief='完成后告诉你', status='running', updated_at=ctx.now())
    ctx.store.tasks.put(task)
    internal_batch(ctx, {'type': 'task_due', 'tsk_id': task.id, 'to': task.owner_node})
    item = traces(ctx).items[0]
    assert item.first_text == '任务到期：整理实验结论'
    assert item.person_names == [] and item.place_name == '系统内部'
    assert task.id not in item.summary
