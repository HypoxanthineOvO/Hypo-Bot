"""发言人的工具参数可限制到已登记场所。"""
import pytest
from pydantic import ValidationError
from hypo_agent.schema import NodeCard, OutboxSendArgs, new_id
from hypo_agent.tools.mcp_schema import chat_outbox_input
from .mcp_support import MCPConnection


def chat_node(ctx, places):
    node = NodeCard(id=new_id('nd'), name='测试发言人', kind='chat', scope='只读', places=places)
    ctx.store.nodes.put(node)
    return node


async def listed_outbox(ctx, node_id):
    connection = MCPConnection(ctx, node_id)
    client, *_ = await connection.start()
    try:
        tools = (await client.list_tools()).tools
        return next(tool.inputSchema for tool in tools if tool.name == 'outbox.send')
    finally:
        await connection.stop()


def test_chat_target_is_single_place_object_without_union():
    original = OutboxSendArgs.model_json_schema()
    schema = chat_outbox_input(OutboxSendArgs, ['sim_qq:activity-group', 'sim_qq:activity-group'])
    target = schema['properties']['target']
    assert target['type'] == 'object' and target['required'] == ['place']
    assert target['additionalProperties'] is False
    assert target['properties'] == {'place': {'type': 'string', 'enum': ['sim_qq:activity-group']}}
    assert target['examples'] == [{'place': 'sim_qq:activity-group'}]
    assert not {'anyOf', 'oneOf', '$ref'} & set(target)
    assert not {'PlaceTarget', 'PersonTarget', 'OwnerTarget'} & set(schema.get('$defs', {}))
    assert schema['properties']['kind']['enum'] == ['say', 'file']
    assert OutboxSendArgs.model_json_schema() == original
    assert 'anyOf' in str(original['properties']['target'])
    # 公共模型照旧拒绝“长得像对象的字符串”，不静默转换。
    with pytest.raises(ValidationError):
        OutboxSendArgs.model_validate({'target': '{"place": "sim_qq:activity-group"}',
                                       'content': [{'type': 'text', 'text': '你好'}]})


def test_chat_without_places_gets_unsatisfiable_place():
    place = chat_outbox_input(OutboxSendArgs, [])['properties']['target']['properties']['place']
    assert place == {'type': 'string', 'not': {}}


@pytest.mark.asyncio
async def test_non_chat_nodes_keep_full_target_union(ctx):
    assert await listed_outbox(ctx, ctx.nodes.director().id) == OutboxSendArgs.model_json_schema()
