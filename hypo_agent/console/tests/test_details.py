from datetime import timedelta
from hypo_agent.console.queries import trace, traces
from hypo_agent.schema import *


def test_detail_and_summary_include_related_current_states(ctx):
    node = ctx.nodes.director()
    batch = Batch(id=new_id('bat'), place_key='console:owner', event_ids=[],
                  opened_at=ctx.now(), status='done')
    ctx.store.batches.put(batch)
    delivery = Delivery(id=new_id('dlv'), trace_id=batch.id, node_id=node.id,
                        events=[], expect='reply', status='finished')
    ctx.store.deliveries.put(delivery)
    send = SendRequest(id=new_id('snd'), trace_id=batch.id, dlv_id=delivery.id, from_node=node.id,
        kind='say', target=PlaceTarget(place='console:owner'), content=[SendContent(type='text', text='未发内容')],
        content_hash='不该显示的哈希', status='blocked',
        verdict=GateVerdict(decision='block', reason='对方不能知道'))
    ctx.store.sends.put(send)
    ask = Ask(id=new_id('ask'), code=23, trace_id=batch.id, from_node=node.id, question='是否继续？',
        context=AskContext(who=ctx.owner().id, where='console:owner', quote='请继续', guess='需要确认'),
        options=['同意', '拒绝'], urgency='now', blocks=SendBlock(snd_id=send.id),
        expires_at=ctx.now() + timedelta(hours=1))
    ctx.store.asks.put(ask)
    cap = CapCall(id=new_id('cap'), trace_id=batch.id, dlv_id=delivery.id, from_node=node.id,
                  capability_id='test.read', args={}, status='waiting_ask')
    ctx.store.cap_calls.put(cap)
    task = Task(id=new_id('tsk'), trace_id=batch.id, owner_node=node.id, title='待完成的任务',
                brief='请跟进', status='waiting_owner', updated_at=ctx.now())
    ctx.store.tasks.put(task)
    ctx.log(batch.id, 'E1', 'gate', '被拦下：对方不能知道', outcome='blocked', confidence=.9)
    detail = trace(ctx, batch.id)
    assert detail.deliveries[0].status == 'finished'
    assert detail.sends[0].content_hash == ''
    assert detail.sends[0].verdict.reason == '对方不能知道'
    assert detail.asks[0].context.who == ctx.owner().name
    assert detail.asks[0].context.where == '控制台'
    assert detail.cap_calls[0].status == 'waiting_ask'
    assert detail.tasks[0].status == 'waiting_owner'
    assert ctx.store.sends.require(send.id).content_hash == '不该显示的哈希'
    summary = traces(ctx, node=node.id).items[0]
    assert summary.node_names == [node.name]
    assert summary.place_name == '控制台'
    assert summary.has_blocked_sends and summary.has_unsent_sends and summary.has_open_asks
    assert summary.steps[0].module_name == '权限检查'
    assert summary.steps[0].confidence == .9
    assert '被拦下' in summary.summary
