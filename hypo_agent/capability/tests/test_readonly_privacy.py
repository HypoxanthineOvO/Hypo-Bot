from unittest.mock import AsyncMock

import pytest

from hypo_agent.schema import AgentError, Label, NodeCard, OwnerTarget, PlaceTarget, Rule, SendContent, SendRequest, ToolInvocation, new_id
from hypo_agent.schema.base import READONLY_PRIVATE


async def test_private_result_taints_outbox_even_with_send_asks_disabled(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    cap = ctx.capability.capability('booking.lessons.list')
    cap.labels = [Label(info_class=READONLY_PRIVATE)]
    transport = ctx.capability.transports['fixture']
    monkeypatch.setattr(transport, 'call', AsyncMock(return_value={'lessons': []}))
    label = Label(info_class=READONLY_PRIVATE, node_id=node.id)
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id='readonly', name='capability.call',
                          arguments={'capability_id': cap.id})
    result = await ctx.tools.invoke(node.id, call)
    assert result['labels'] == [label.model_dump()]
    assert label in ctx.store.get_delivery_labels(delivery.id)
    assert label in ctx.store.nodes.require(node.id).seen_labels

    ctx.config.current.gate.ask_before_send = False
    ctx.store.rules.put(Rule(info_class=READONLY_PRIVATE, min_level=0, scope='global'))
    locked_rule = ctx.gate.rule_for(label)
    assert locked_rule.never and locked_rule.min_level == 4
    request = SendRequest(id=new_id('snd'), trace_id=delivery.trace_id, from_node=node.id, dlv_id=delivery.id,
                          kind='say', target=PlaceTarget(place='sim_wechat:teacher-direct'),
                          content=[SendContent(type='text', text='dummy')], content_hash='dummy')
    external = AsyncMock(side_effect=AssertionError('私有信息不得发往外部渠道'))
    monkeypatch.setattr(ctx.http, 'request', external)
    assert (await ctx.gate.submit(request)).status == 'blocked'
    notice = ctx.store.sends.require('snd_gate_block_' + request.id)
    assert notice.status == 'sent' and ctx.store.get_send_route(notice.id) == 'console:owner'
    assert '信息权限限制' in notice.content[0].text and 'dummy' not in notice.content[0].text
    external.assert_not_awaited()
    owner = request.model_copy(update={'target': OwnerTarget(owner_tier='info')})
    assert (await ctx.gate.verdict(owner, set(), [])).decision == 'allow'

    ctx.store.nodes.put(NodeCard(id='nd_readonly_chat', name='发言人', kind='chat', scope='测试'))
    ctx.store.nodes.put(NodeCard(id='nd_readonly_manager', name='经理', kind='manager', scope='测试'))
    deliver = AsyncMock()
    monkeypatch.setattr(ctx.runtime, 'deliver', deliver)
    with pytest.raises(AgentError, match='不能转交发言人'):
        await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id='bad-handoff', name='route.handoff',
            arguments={'node_id': 'nd_readonly_chat', 'reason': 'dummy'}))
    deliver.assert_not_awaited()
    await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id='good-handoff', name='route.handoff',
        arguments={'node_id': 'nd_readonly_manager', 'reason': 'dummy'}))
    forwarded = deliver.await_args.args[0]
    assert label in ctx.store.get_delivery_labels(forwarded.id)
    assert label in ctx.store.nodes.require(forwarded.node_id).seen_labels
