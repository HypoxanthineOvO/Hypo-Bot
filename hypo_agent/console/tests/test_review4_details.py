import pytest
from hypo_agent import schema as s
from hypo_agent.console.detail_names import DETAIL_MODELS
from hypo_agent.console.presentation import Presentation


def test_session_output_is_registered_and_preserves_exact_text(ctx):
    assert DETAIL_MODELS['session_output'] is s.SessionOutputDetail
    detail = s.SessionOutputDetail(type='text', seq=2, text='GPU第2步 waiting_ask nd_demo',
                                  impl='fake', backend='fake').model_dump(mode='json')
    entry = ctx.entry('system', 'D1', 'session_output', '会话输出', detail=detail)
    assert Presentation(ctx).model(entry).detail == detail
    assert entry.detail == detail


@pytest.mark.parametrize('kind', ['route', 'capability', 'send', 'gate'])
def test_new_public_detail_fields_preserve_actual_data_and_only_fill_names(ctx, kind):
    node = ctx.nodes.director()
    if kind == 'route':
        detail = s.RouteDetail(rules=[s.RouteRule(number=1, text='按第1条实际检查', matched=False)],
            action='director', target=s.DetailEntity(id=node.id))
        path, name = ('target', 'name'), node.name
    elif kind == 'capability':
        capability = ctx.config.current.capabilities.capabilities[0]
        detail = s.CapabilityDetail(capability=s.DetailEntity(id=capability.id), arguments={}, status='ok',
            result={'status': 'running', 'id': node.id, 'name': '', 'text': 'GPU第2步', 'p': .31})
        path, name = ('capability', 'name'), capability.title
    elif kind == 'send':
        channel = ctx.config.current.channels.channels[0]
        detail = s.SendDetail(channel_kind='simulated', channel=s.DetailEntity(id=channel.id),
            attempt=2, round=1, status='sent', phase='result', round_attempt=1,
            adapter_response={'status': 'sent', 'channel_message_id': 'remote-actual'})
        path, name = ('channel', 'name'), channel.title or channel.id
    else:
        info_class, title = next(iter(ctx.config.current.gate.info_class_names.items()))
        detail = s.GateDetail(checks=[s.GateRuleCheck(
            label=s.DetailLabel(info_class=info_class, node_id=node.id, node_name='历史节点'),
            required_level=1, recipient_level=2, result='pass', calculation=s.GateLevelCalculation(
                scope='node', result=2, explanation='实际关系等级为2'))], decision='allow')
        path, name = ('checks', 0, 'label', 'name'), title
    original = detail.model_dump(mode='json')
    expected = detail.model_dump(mode='json')
    value = expected
    for key in path[:-1]:
        value = value[key]
    value[path[-1]] = name
    entry = ctx.entry('system', 'D1', kind, '处理明细', detail=original)
    assert Presentation(ctx).model(entry).detail == expected
    assert entry.detail == original
