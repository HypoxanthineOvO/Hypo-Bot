from types import SimpleNamespace
import pytest
from hypo_agent.console.names import channel_name
from hypo_agent.console.queries import trace
from hypo_agent.console.presentation import asks
from hypo_agent.schema import Ask, AskChange, AskContext, Batch, new_id


@pytest.mark.parametrize('id', ['wechat_owner', 'wechat', 'qq', 'tg', 'sim_telegram', 'custom'])
def test_channel_name_uses_config_title_or_exact_id(id):
    assert channel_name(SimpleNamespace(id=id, title='')) == id
    assert channel_name(SimpleNamespace(id=id, title='我的渠道')) == '我的渠道'
    assert channel_name(None) == '内部事件'


@pytest.mark.parametrize('before', ['', '旧规则\nGPU项目第2步\nwaiting_ask', '引用 nd_demo 和 evt_demo 不改写'])
def test_ask_change_preserves_complete_text_in_list_and_trace(ctx, before):
    person = next(person for person in ctx.store.persons.list() if person.accounts)
    account = person.accounts[0].account
    batch = Batch(id=new_id('bat'), event_ids=[], place_key='console:owner',
                  opened_at=ctx.now(), status='routed')
    ctx.store.batches.put(batch)
    after = f'新规则\nGPU项目第3步\n账号 {account}'
    ask = Ask(id=new_id('ask'), code=21, trace_id=batch.id, from_node='core',
        question='修改判断方式吗？', context=AskContext(who='你', where='控制台', quote='', guess='修改规则'),
        change=AskChange(subject='项目规则', before=before, after=after), options=['同意', '拒绝'],
        urgency='now', expires_at=ctx.now())
    ctx.store.asks.put(ask)
    for rendered in (asks(ctx)[0], trace(ctx, batch.id).asks[0]):
        assert rendered.change.subject == '项目规则'
        assert rendered.change.before == before
        assert rendered.change.after == after.replace(account, person.name)
    assert ctx.store.asks.require(ask.id).change.after == after
