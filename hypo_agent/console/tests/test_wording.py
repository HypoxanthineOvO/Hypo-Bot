import pytest
from hypo_agent.console.health import overview, judge_health
from hypo_agent.console.presentation import Presentation
from hypo_agent.console.queries import traces
from hypo_agent.schema import *


def test_summary_translates_explanations_but_preserves_first_message(ctx):
    original = '现在 waiting_judge，尚未分类'
    batch = Batch(id=new_id('bat'), event_ids=[], place_key='console:owner', opened_at=ctx.now(), status='waiting_judge')
    event = Event(id=new_id('evt'), kind='message', bat_id=batch.id, dedup_key='console:wording',
        occurred_at=ctx.now(), received_at=ctx.now(), channel_id='console', content=[Content(type='text', text=original)],
        place=Place(id='owner', kind='direct', title='控制台'), sender=Sender(account='console-owner', display_name='你'))
    batch.event_ids.append(event.id)
    ctx.store.events.put(event)
    ctx.store.batches.put(batch)
    ctx.log(batch.id, 'B2', 'judge', '仍 waiting_judge，尚未分类')
    result = traces(ctx).items[0]
    assert result.first_text == original
    assert f'“{original}”' in result.summary
    assert result.summary.endswith('；等待判断')
    assert result.steps[0].summary == '仍 等待判断，暂未判断'


def test_ask_context_translates_states_and_unknown_references(ctx):
    ask = Ask(id=new_id('ask'), code=3, trace_id='system', from_node='core', question='是否继续？',
        context=AskContext(who='director', where='console:owner', quote='请检查',
        guess='waiting_ask；引用 dlv_not_saved 和 fil_not_saved；尚未分类'),
        options=['同意', '拒绝'], urgency='nightly', expires_at=ctx.now())
    result = Presentation(ctx).model(ask)
    assert result.context.who == ctx.nodes.director().name
    assert result.context.where == '控制台'
    assert result.context.guess == '等你答复；引用 相关派送 和 相关文件；暂未判断'
    assert ask.context.guess.startswith('waiting_ask')
    assert result.status == 'open' and result.urgency == 'nightly'


@pytest.mark.asyncio
async def test_overview_explanations_use_human_words(ctx):
    ctx.log('system', 'core', 'error', 'bat_not_saved 仍 waiting_judge，尚未分类',
            detail={'status': 'dry_run', 'delivery': 'dlv_not_saved', 'explanation': '现在 dry_run'})
    result = await overview(ctx)
    entry = result.system_journal[-1]
    assert entry.summary == '相关批次 仍 等待判断，暂未判断'
    assert entry.detail == {'status': 'dry_run', 'delivery': 'dlv_not_saved', 'explanation': '现在 dry_run'}
    assert entry.module == 'core' and entry.action == 'error'
    ctx.judge = None
    assert judge_health(ctx).detail == '暂未取得判断器状态'
