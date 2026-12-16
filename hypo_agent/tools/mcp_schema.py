"""Model-facing MCP schemas; the public ToolInvocation contract is unchanged."""
from functools import lru_cache
import json

from hypo_agent.schema import ObjectCard, Quote
from hypo_agent.schema.deadline import DeadlineReport


def _inline_refs(schema_node, defs):
    if isinstance(schema_node, list):
        return [_inline_refs(item, defs) for item in schema_node]
    if not isinstance(schema_node, dict):
        return schema_node
    ref = schema_node.get('$ref', '')
    if ref.startswith('#/$defs/'):
        resolved = _inline_refs(defs[ref.removeprefix('#/$defs/')], defs)
        siblings = {key: value for key, value in schema_node.items() if key != '$ref'}
        return {**resolved, **_inline_refs(siblings, defs)}
    return {key: _inline_refs(value, defs) for key, value in schema_node.items() if key != '$defs'}


def _flatten_nullable(schema_node):
    if isinstance(schema_node, list):
        return [_flatten_nullable(item) for item in schema_node]
    if not isinstance(schema_node, dict):
        return schema_node
    schema = {key: _flatten_nullable(value) for key, value in schema_node.items()}
    variants = schema.get('anyOf', [])
    null_type = {'type': 'null'}
    if len(variants) == 2 and null_type in variants:
        value_type = next(variant for variant in variants if variant != null_type)
        if isinstance(value_type.get('type'), str):
            del schema['anyOf']
            schema = {**value_type, **schema, 'type': [value_type['type'], 'null']}
            if 'enum' in schema:
                schema['enum'] = [*schema['enum'], None]
    return schema


def node_propose_input(args):
    schema = args.model_json_schema()
    defs = schema.pop('$defs', {})
    node_schema = _inline_refs(defs['NodeDraft'], defs)
    place_schema = _inline_refs(defs['PlaceDraft'], defs)
    properties = {}
    for kind, draft in (('node', node_schema), ('place', place_schema)):
        for name, field in _flatten_nullable(draft['properties']).items():
            if name == 'kind':
                continue
            description = field.get('description', '')
            requirement = ' 必填。' if name in draft.get('required', ()) else ''
            properties[name] = {**field, 'description': f'[kind="{kind}"]{requirement} {description}'.strip()}
    properties['kind'] = {
        'type': 'string', 'title': 'Kind', 'enum': ['director', 'manager', 'chat', 'direct', 'group'],
        'description': '[kind="node"] 可填 director、manager、chat。'
                       '[kind="place"] 可填 direct、group。无需设置时省略此字段。',
    }
    schema['properties']['draft'] = {
        'type': 'object', 'additionalProperties': False, 'title': 'Draft',
        'description': '节点草案（kind=\'node\'）或场所草案（kind=\'place\'，必填 place_key）',
        'properties': properties,
    }
    return _inline_refs(schema, defs)


def people_propose_input(args):
    schema = args.model_json_schema()
    return _inline_refs(schema, schema.pop('$defs', {}))


def archive_write_input(args):
    schema = args.model_json_schema()
    quote = Quote.model_json_schema()
    obj = ObjectCard.model_json_schema()
    schema.setdefault('$defs', {}).update(obj.pop('$defs', {}))
    for key in ('id',):
        quote['required'].remove(key)
    for key in ('version', 'source_refs', 'updated_at'):
        obj['properties'].pop(key)
    # Existing object edits merge the supplied fields with the stored card.
    obj['required'] = []
    obj['allOf'] = [{'if': {'not': {'required': ['id']}},
                     'then': {'required': ['type', 'title', 'body']}}]
    quote['properties']['speaker']['description'] = '派送身份中的说话人编号，不是显示名。'
    quote['properties']['event_id']['description'] = '对应原始消息的事件编号。'
    quote['properties']['at']['description'] = '原始消息的发生时间（带时区）。'
    quote['properties']['attached_to']['description'] = '已查到的关联项目或对象编号；归属未知可先留空。'
    guide = {'type': 'object', 'properties': {'scopes': schema['properties']['scopes'],
                                            'applies_to': {'type': 'string'}}}
    schema['oneOf'] = [
        {'properties': {'kind': {'const': kind}, 'data': data}, 'required': ['kind', 'data']}
        for kind, data in (
            ('quote', quote), ('object', obj), ('guide', guide),
            ('deadline', DeadlineReport.model_json_schema()),
            ('correction', {'type': 'object', 'additionalProperties': False, 'required': ['supersedes'],
                            'properties': {'supersedes': {'type': 'string'}}}),
        )
    ]
    deadline = schema['oneOf'][-2]['properties']['data']
    deadline['allOf'] = [{'if': {'properties': {'kind': {'const': 'explicit'}}},
        'then': {'required': ['due_at'], 'properties': {'due_at': {'type': 'string', 'format': 'date-time'}}},
        'else': {'properties': {'due_at': {'type': 'null'}, 'for_event_id': {'type': 'null'}}}}]
    return schema


def chat_outbox_input(args, places):
    """发言人只能向自己的场所说话：target 收成单一的场所对象，不再给联合类型。"""
    schema = args.model_json_schema()
    allowed = list(dict.fromkeys(places))
    schema['properties']['kind'] = {**schema['properties']['kind'], 'enum': ['say', 'file']}
    place = {'type': 'string', 'enum': allowed} if allowed else {'type': 'string', 'not': {}}
    schema['properties']['target'] = {
        'type': 'object', 'required': ['place'], 'additionalProperties': False,
        'properties': {'place': place},
        'description': '填入一个场所对象，只能选择本发言人绑定的场所。',
    }
    if allowed:
        schema['properties']['target']['examples'] = [{'place': allowed[0]}]
    for name in ('PlaceTarget', 'PersonTarget', 'OwnerTarget'):
        schema.get('$defs', {}).pop(name, None)
    return schema


def model_input(name, args, node, *, narrow_chat_target=False):
    """为 Pi 的工具列表提供模型侧参数 schema。"""
    kind = node.kind if node else None
    places = tuple(dict.fromkeys(node.places)) if kind == "chat" else ()
    # The argument model class identifies the tool definition. Give each
    # caller its own mutable tree so a consumer cannot poison future specs.
    return json.loads(_encoded_schema(name, args, kind, places, narrow_chat_target))


@lru_cache(maxsize=256)
def _encoded_schema(name, args, kind, places, narrow_chat_target):
    return json.dumps(_schema(name, args, kind, places, narrow_chat_target), ensure_ascii=False)


def _schema(name, args, kind, places, narrow_chat_target):
    if name == 'archive.write':
        return archive_write_input(args)
    if name == 'node.propose':
        return node_propose_input(args)
    if name == 'people.propose':
        return people_propose_input(args)
    if (narrow_chat_target and name == 'outbox.send'
            and kind == 'chat'):
        return chat_outbox_input(args, places)
    if name == 'context.messages' and kind == 'chat':
        schema = args.model_json_schema()
        schema['properties']['place_key'] = {'type': 'string', 'enum': list(places)}
        schema['required'] = [*schema.get('required', []), 'place_key']
        return schema
    return args.model_json_schema()
