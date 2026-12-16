import json

import pytest

from hypo_agent.schema.proposals import NodeDraft, PlaceDraft
from hypo_agent.schema.tool_args import ArchiveSearchArgs, ArchiveWriteArgs
from hypo_agent.schema.tool_more import NodeProposeArgs, PeopleProposeArgs
from hypo_agent.tools.mcp_schema import _inline_refs, model_input

from .mcp_support import MCPConnection


PROPOSALS = (
    {'kind': 'place', 'draft': {'place_key': 'sim_qq:project-group', 'title': '项目群',
                               'kind': 'group', 'speak_policy': 'authorized',
                               'profile': {'purpose': '工作群', 'tone': '礼貌简洁'}}, 'reason': '登记场所'},
    {'kind': 'node', 'draft': {'name': '项目群发言人', 'kind': 'chat', 'aliases': ['项目助手'],
                              'places': ['sim_qq:project-group'], 'base_labels': [{'info_class': 'project'}]},
     'reason': '登记节点'},
)


def test_inline_refs_preserves_reference_siblings():
    schema = {'$defs': {'Name': {'type': 'string', 'description': '原说明'}},
              'items': [{'$ref': '#/$defs/Name', 'description': '覆盖说明', 'default': '示例'}]}
    assert _inline_refs(schema, schema['$defs']) == {
        'items': [{'type': 'string', 'description': '覆盖说明', 'default': '示例'}]}


def test_node_propose_exposes_concrete_draft_properties():
    schema = model_input('node.propose', NodeProposeArgs, None)
    draft = schema['properties']['draft']
    serialized = json.dumps(schema)
    assert '"$defs"' not in serialized and '"$ref"' not in serialized
    assert '"anyOf"' not in json.dumps(draft)
    assert draft['type'] == 'object' and draft['additionalProperties'] is False
    assert set(draft['properties']) == set(NodeDraft.model_fields) | set(PlaceDraft.model_fields)
    assert draft['properties']['kind']['enum'] == ['director', 'manager', 'chat', 'direct', 'group']
    assert '[kind="place"]' in draft['properties']['place_key']['description']
    assert '[kind="node"]' in draft['properties']['aliases']['description']


@pytest.mark.parametrize('proposal', PROPOSALS, ids=('place', 'node'))
def test_node_propose_payload_validates(proposal):
    parsed = NodeProposeArgs.model_validate(proposal)
    assert isinstance(parsed.draft, PlaceDraft if proposal['kind'] == 'place' else NodeDraft)
    jsonschema = pytest.importorskip('jsonschema')
    jsonschema.validate(proposal, model_input('node.propose', NodeProposeArgs, None))


def test_people_propose_inlines_draft_and_nested_references():
    schema = model_input('people.propose', PeopleProposeArgs, None)
    serialized = json.dumps(schema)
    assert '"$defs"' not in serialized and '"$ref"' not in serialized
    assert schema['properties']['draft']['type'] == 'object'


def test_archive_tools_expose_optional_lifecycle_fields():
    search = model_input("archive.search", ArchiveSearchArgs, None)
    assert search["properties"]["include_stale"]["default"] is False
    write = model_input("archive.write", ArchiveWriteArgs, None)
    variants = {option["properties"]["kind"]["const"]: option["properties"]["data"] for option in write["oneOf"]}
    for kind in ("object", "quote"):
        assert {"temporal_kind", "as_of", "expires_at"} <= variants[kind]["properties"].keys()
        assert "temporal_kind" not in variants[kind]["required"]
    assert "superseded_by" in variants["object"]["properties"]
    assert "superseded_by" not in variants["quote"]["properties"]


@pytest.mark.parametrize('backend', ('pi', 'fake'))
async def test_tools_list_uses_proposal_overrides_on_model_backends(ctx, backend):
    ctx.config.current.runtime.backend = backend
    connection = MCPConnection(ctx)
    client, *_ = await connection.start()
    try:
        schemas = {tool.name: tool.inputSchema for tool in (await client.list_tools()).tools}
    finally:
        await connection.stop()
    for name, args in (('node.propose', NodeProposeArgs), ('people.propose', PeopleProposeArgs)):
        expected = args.model_json_schema() if backend == 'fake' else model_input(name, args, None)
        assert schemas[name] == expected


def test_cached_chat_schema_is_scoped_and_mutation_safe():
    from types import SimpleNamespace
    from hypo_agent.schema import TOOL_MODELS

    node = SimpleNamespace(kind="chat", places=["tg:1"])
    args = TOOL_MODELS["outbox.send"][0]

    def targets():
        schema = model_input("outbox.send", args, node, narrow_chat_target=True)
        return schema["properties"]["target"]["properties"]["place"]["enum"]

    targets().append("tg:other")
    assert targets() == ["tg:1"]
    node.places = ["tg:2"]
    assert targets() == ["tg:2"]
