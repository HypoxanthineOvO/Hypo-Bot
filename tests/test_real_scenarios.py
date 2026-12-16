from hypo_agent.schema import ArchiveWriteArgs
from hypo_agent.tools.mcp_schema import archive_write_input


def test_mcp_schema_exposes_nested_required_quote_fields_without_changing_contract():
    original = ArchiveWriteArgs.model_json_schema()
    enriched = archive_write_input(ArchiveWriteArgs)
    branch = enriched['oneOf'][0]['properties']
    assert branch['kind'] == {'const': 'quote'}
    assert set(branch['data']['required']) == {'speaker', 'text', 'event_id', 'at'}
    assert 'attached_to' in branch['data']['properties']
    assert ArchiveWriteArgs.model_json_schema() == original and 'oneOf' not in original
