import json

from hypo_agent.schema import TOOL_MODELS
from scripts.schema_export import documents, render


def test_contracts_serialize_current_models():
    contracts = documents()
    for name, document in contracts.items():
        assert json.loads(render(document)) == document, name
    assert contracts["tools.json"].keys() == TOOL_MODELS.keys()
    documents_core = contracts["core.openapi.json"]
    paths = documents_core["paths"]
    assert "/v1/console/facets" in paths
    assert paths["/v1/console/stream"]["get"]["responses"]["200"]["content"]["text/event-stream"]
    assert "400" in paths["/v1/console/say"]["post"]["responses"]
