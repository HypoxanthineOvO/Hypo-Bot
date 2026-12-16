from hypo_agent.schema import (TraceSummary, TraceResult, TRACE_RESULT_NAMES,
                               FacetsResponse, Batch, now, Capability)
from scripts.schema_export import documents


def test_display_contract_defaults_and_all_result_values():
    batch = Batch(id="bat_test", place_key="internal", event_ids=[], opened_at=now(), status="done")
    summary = TraceSummary(batch=batch, summary="完成", last_at=now(), outcomes=[], node_ids=[], person_ids=[])
    assert summary.first_text == summary.channel_name == "" and summary.result is None
    assert len(TraceResult) == 9 and TRACE_RESULT_NAMES[TraceResult.WAITING_ASK] == "等你答复"
    facets = FacetsResponse(categories=[], nodes=[], persons=[], outcomes=[])
    assert not any((facets.info_classes, facets.capabilities, facets.places, facets.channels, facets.results))
    cap = Capability(id="demo", title="演示", description="样例", input_schema={}, output_schema={},
        effect="read", transport={"type": "fixture"}, value_names={"account": {"demo": "演示账号"}})
    assert cap.value_names["account"]["demo"] == "演示账号"


def test_result_query_is_declared_with_outcome():
    operation = documents()["core.openapi.json"]["paths"]["/v1/console/traces"]["get"]
    names = {parameter["name"] for parameter in operation["parameters"]}
    assert {"result", "outcome"} <= names
