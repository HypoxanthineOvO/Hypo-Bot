import pytest
from hypo_agent.console.presentation import Presentation
from hypo_agent.console.queries import traces
from hypo_agent.console.spacing import generated_spacing
from hypo_agent.schema import *


@pytest.mark.parametrize(('original', 'expected'), [
    ('在GPU项目群检查第2批', '在 GPU 项目群检查第 2 批'),
    ('第12步GPU可用', '第 12 步 GPU 可用'),
    ('版本v2正常', '版本 v2 正常'),
    ('中文之间不加空格', '中文之间不加空格'),
    ('在 GPU 项目群检查第 2 批', '在 GPU 项目群检查第 2 批'),
    ('在GPU群引用“GPU项目第2步”', '在 GPU 群引用“GPU项目第2步”'),
    ('在GPU群引用“原话含‘GPU项目2’”', '在 GPU 群引用“原话含‘GPU项目2’”'),
])
def test_generated_spacing_only_adds_boundary_spaces(original, expected):
    assert generated_spacing(original) == expected
    assert generated_spacing(expected) == expected


@pytest.mark.parametrize('original', ['GPU模拟器咋样了，第2步完成了吗', 'GPU项目“第2步怎么做'])
def test_summary_formats_generated_prefix_not_quoted_message(ctx, original):
    batch = Batch(id=new_id('bat'), event_ids=[], place_key='sim_qq:spacing-group',
                  opened_at=ctx.now(), status='done')
    event = Event(id=new_id('evt'), kind='message', bat_id=batch.id, dedup_key='spacing:test',
        occurred_at=ctx.now(), received_at=ctx.now(), channel_id='sim_qq',
        content=[Content(type='text', text=original)], place=Place(id='spacing-group', kind='group', title='GPU项目群'),
        sender=Sender(account='spacing-person', display_name='学弟小王'))
    batch.event_ids.append(event.id)
    ctx.store.events.put(event)
    ctx.store.batches.put(batch)
    result = traces(ctx).items[0]
    assert result.summary == f'学弟小王在 GPU 项目群说：“{original}”；只记录'
    assert result.first_text == original
    assert ctx.store.events.require(event.id).content[0].text == original


def test_explanations_are_spaced_but_context_quote_stays_original(ctx):
    original = 'GPU模拟器第2步'
    ask = Ask(id=new_id('ask'), code=3, trace_id='system', from_node='core', question='是否执行第2步？',
        context=AskContext(who='你', where='GPU项目群', quote=original, guess='在GPU项目群检查第2批'),
        options=['同意', '拒绝'], urgency='nightly', expires_at=ctx.now())
    result = Presentation(ctx).model(ask)
    assert result.question == '是否执行第 2 步？'
    assert result.context.where == 'GPU 项目群'
    assert result.context.guess == '在 GPU 项目群检查第 2 批'
    assert result.context.quote == original
    assert ask.context.guess == '在GPU项目群检查第2批'
    entry = ctx.entry('system', 'core', 'accept', '在GPU节点检查第2次', detail={'explanation': 'GPU节点正常'})
    rendered = Presentation(ctx).model(entry)
    assert rendered.summary == '在 GPU 节点检查第 2 次'
    assert rendered.detail['explanation'] == 'GPU节点正常'
