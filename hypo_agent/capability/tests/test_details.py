from unittest.mock import AsyncMock
import pytest
from hypo_agent.schema import CapabilityDetail, CapCall, new_id


def call_for(active_delivery, capability_id):
    node, delivery = active_delivery
    return CapCall(id=new_id("cap"), trace_id=delivery.trace_id, dlv_id=delivery.id,
        from_node=node.id, capability_id=capability_id, args={}, status="received")


def details(ctx, call):
    entries = ctx.store.journal.list(trace_id=call.trace_id)
    return [CapabilityDetail.model_validate(entry.detail) for entry in entries
            if entry.module == "X1" and entry.action == "capability"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cap_id", ["booking.lessons.list", "booking.lessons.create",
    "payments.records.query", "project.sessions.recent", "project.files.get"])
async def test_five_samples_have_complete_public_details(ctx, active_delivery, cap_id):
    call = call_for(active_delivery, cap_id)
    result = await ctx.capability.call(call)
    await ctx.capability.call(call)
    records = details(ctx, call)
    assert {d.status for d in records} >= {"received", "running", "ok"}
    for detail in records:
        assert detail.capability.id == cap_id
        assert detail.capability.name == ctx.capability.capability(cap_id).title
        assert detail.arguments == call.args and detail.transport == "fixture"
        if detail.status == "ok":
            assert detail.labels and all(label.name for label in detail.labels)
            assert detail.labels[0].node_id == call.from_node
        else:
            assert detail.labels == []
    final = next(d for d in records if d.status == "ok")
    assert final.result_summary and final.result_summary != "尚未返回结果"
    assert all(d.result is None for d in records if d.status in ("received", "running"))
    if cap_id != "project.files.get":
        assert final.result == result.result
    if cap_id == "booking.lessons.list":
        assert final.result_summary == "1 节课"
    elif cap_id == "booking.lessons.create":
        assert final.result_summary == "已登记 1 节课"
    elif cap_id == "payments.records.query":
        assert final.result_summary == "1 笔付款，合计 500"
    elif cap_id == "project.sessions.recent":
        assert "阶段：3090Ti 校准" in final.result_summary
        assert "状态：" in final.result_summary and "更新于 11 月 17 日" in final.result_summary
    if cap_id == "project.files.get":
        registered = result.result["files"][0]
        assert final.result == {"files": [{k: registered[k] for k in ("name", "size", "mime")}]}
        assert final.result_summary.startswith("1 个附件：")
        assert result.result["files"][0]["name"] in final.result_summary
        assert "不含真实项目数据" not in final.result_summary
        assert "fil_" not in final.result_summary and "capability/" not in final.result_summary


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "mcp"])
async def test_real_transport_details_are_not_reported_as_fixture(ctx, active_delivery, transport):
    cap = ctx.capability.capability("booking.lessons.list")
    cap.transport.type = transport
    service = ctx.capability.transports[transport]
    service.call = AsyncMock(return_value={"description": "长内容" * 1000,
        "files": [{"name": "说明.txt", "text": "附件的私有正文"}]})
    call = call_for(active_delivery, cap.id)
    result = await ctx.capability.call(call)
    assert result.status == "ok"
    records = details(ctx, call)
    assert all(detail.transport == transport for detail in records)
    final = records[-1].result_summary
    assert len(final) <= 4100 and "[已截断，原文 3000 字" in final
    assert "说明.txt" in final and "附件的私有正文" not in final


@pytest.mark.asyncio
async def test_failed_unknown_recovery_and_notification_records_use_public_model(ctx, active_delivery, monkeypatch):
    call = call_for(active_delivery, "booking.lessons.create")
    ctx.capability.transport.call = AsyncMock(side_effect=ConnectionError("测试断线"))
    monkeypatch.setattr(ctx.gate, "notify_owner", AsyncMock(side_effect=ConnectionError("通知断线")))
    assert (await ctx.capability.call(call)).status == "unknown"
    await ctx.capability.start()
    records = details(ctx, call)
    unknown = next(detail for detail in records if detail.status == "unknown")
    assert unknown.result_summary is None and unknown.error.code == "unavailable"
    assert records[0].status == "received" and records[0].result_summary is None
    assert all(detail.capability.name and detail.transport == "fixture" for detail in records)
    assert all(detail.labels == [] for detail in records)
