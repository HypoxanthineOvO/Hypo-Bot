from hypo_agent.console.presentation import Presentation
from hypo_agent.schema import *


def render(ctx, detail):
    return Presentation(ctx).model(ctx.entry('system', 'D1', 'tool_call', '处理明细',
                                             detail=detail.model_dump(mode='json'))).detail


def test_entity_names_are_filled_without_changing_ids_or_existing_names(ctx):
    owner, node = ctx.owner(), ctx.nodes.director()
    channel = ctx.config.current.channels.channels[0]
    detail = LookupDetail(channel=DetailEntity(id=channel.id), account_display='已经替换的姓名',
        person=DetailEntity(id=owner.id), level=2, level_source='relation',
        relation_node=DetailEntity(id=node.id), is_owner=False, confirmed_by_owner=True)
    result = render(ctx, detail)
    assert result['channel'] == {'id': channel.id, 'name': channel.title or channel.id}
    assert result['person'] == {'id': owner.id, 'name': owner.name}
    assert result['relation_node'] == {'id': node.id, 'name': node.name}
    assert result['level_source'] == 'relation' and result['level'] == 2
    detail.person.name = '当时的名字'
    assert render(ctx, detail)['person']['name'] == '当时的名字'
    assert detail.channel.name == ''


def test_labels_and_capability_names_fill_only_missing_fields(ctx):
    capability = ctx.config.current.capabilities.capabilities[0]
    info_class, title = next(iter(ctx.config.current.gate.info_class_names.items()))
    node = ctx.nodes.director()
    detail = CapabilityDetail(capability=DetailEntity(id=capability.id), arguments={'node': node.id},
        result_summary={'status': 'ok'}, transport='fixture', status='ok', labels=[
        DetailLabel(info_class=info_class, node_id=node.id),
        DetailLabel(info_class=info_class, name='历史类别', node_id=node.id, node_name='历史节点')])
    result = render(ctx, detail)
    assert result['capability'] == {'id': capability.id, 'name': capability.title}
    assert result['labels'][0] == {'info_class': info_class, 'name': title, 'node_id': node.id, 'node_name': node.name}
    assert result['labels'][1]['name'] == '历史类别' and result['labels'][1]['node_name'] == '历史节点'
    assert result['arguments']['node'] == node.id
    assert result['result_summary']['status'] == 'ok'


def test_place_names_and_unknown_entity_fallbacks(ctx):
    place = ctx.store.places.list()[0]
    detail = SendDetail(channel=DetailEntity(id='unknown-channel'), place=DetailEntity(id=place.place_key),
        content=[], adapter_response=None, attempt=0, round=1, status='sending')
    result = render(ctx, detail)
    assert result['place'] == {'id': place.place_key, 'name': place.title}
    assert result['channel']['name'] == '未登记的渠道'
    assert result['adapter_response'] is None and result['attempt'] == 0


def test_detail_accounts_still_redacted_but_argument_keys_and_values_preserved(ctx):
    person = next(person for person in ctx.store.persons.list() if person.accounts)
    account = person.accounts[0].account
    detail = ToolCallDetail(tool_name='example', arguments={'recipient': account, 'status': 'waiting_ask'},
                            result={'account': '不应回显'}, latency_ms=0)
    result = render(ctx, detail)
    assert result['arguments'] == {'recipient': person.name, 'status': 'waiting_ask'}
    assert result['result'] == {'account': ''}
