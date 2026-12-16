from unittest.mock import AsyncMock
import pytest
from hypo_agent.schema import CapabilityDetail, CapCall, new_id
from hypo_agent.capability import Capabilities
from hypo_agent.capability.results import detail_result, file_metadata, json_size, RESULT_LIMIT_BYTES


def make_call(active_delivery):
    node, delivery = active_delivery
    return CapCall(id=new_id("cap"), trace_id=delivery.trace_id, dlv_id=delivery.id,
        from_node=node.id, capability_id="booking.lessons.list", args={}, status="received")


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"text": "中文\n\"\\\x00" * 3000},
    {"lessons": [{"id": i, "note": "课程记录" * 30} for i in range(1000)]},
    {"超长字段名" * 3000: "记录"},
])
async def test_large_completed_result_is_bounded_and_summary_marks_truncation(ctx, active_delivery, monkeypatch, payload):
    monkeypatch.setattr(ctx.capability.transport, "call", AsyncMock(return_value=payload))
    call = make_call(active_delivery)
    completed = await ctx.capability.call(call)
    assert completed.status == "ok" and completed.result == payload
    entries = [e for e in ctx.store.journal.list(trace_id=call.trace_id) if e.module == "X1"]
    records = [CapabilityDetail.model_validate(entry.detail) for entry in entries]
    assert records[0].result is None and records[1].result is None
    final = records[-1]
    assert final.result["truncated"] is True and "data" in final.result
    assert json_size(final.result) <= RESULT_LIMIT_BYTES
    assert "已截断" in final.result_summary
    if "lessons" in payload:
        assert final.result_summary.startswith("1000 节课")
        assert isinstance(final.result["data"]["lessons"], list)
        assert len(final.result["data"]["lessons"]) < 1000
    assert ctx.store.cap_calls.require(call.id).result == payload


def test_json_limit_boundary_preserves_small_result_exactly():
    payload = {"text": "x" * (RESULT_LIMIT_BYTES - json_size({"text": ""}))}
    result, truncated = detail_result(payload)
    assert json_size(payload) == RESULT_LIMIT_BYTES
    assert result == payload and not truncated
    payload["text"] += "x"
    result, truncated = detail_result(payload)
    assert truncated and json_size(result) <= RESULT_LIMIT_BYTES


def test_file_details_keep_only_registered_metadata_even_when_nested():
    value = {"nested": {"files": [{"name": "样例.txt", "size": 12, "mime": "text/plain",
        "text": "附件私有正文", "content_base64": "c2VjcmV0", "path": "capability/private",
        "id": "fil_private", "origin": "cap_private", "labels": [{"info_class": "project_file"}]}]}}
    expected = {"nested": {"files": [{"name": "样例.txt", "size": 12, "mime": "text/plain"}]}}
    assert file_metadata(value) == expected
    assert detail_result(value) == (expected, False)
    assert "text" in value["nested"]["files"][0]


@pytest.mark.asyncio
async def test_recovered_success_records_registered_result_not_raw_file_content(ctx, active_delivery):
    call = make_call(active_delivery)
    call.capability_id, call.status = "project.files.get", "running"
    capability = ctx.capability.capability(call.capability_id)
    await ctx.capability.transport.call(capability, call.id, call.args)
    ctx.store.cap_calls.put(call)
    restarted = Capabilities(ctx)
    await restarted.start()
    recovered = ctx.store.cap_calls.require(call.id)
    assert recovered.status == "ok"
    entries = [e for e in ctx.store.journal.list(trace_id=call.trace_id) if e.module == "X1"]
    records = [CapabilityDetail.model_validate(entry.detail) for entry in entries]
    assert all(r.result is None for r in records if r.status != "ok")
    registered = recovered.result["files"][0]
    assert records[-1].result == {"files": [{k: registered[k] for k in ("name", "size", "mime")}]}
