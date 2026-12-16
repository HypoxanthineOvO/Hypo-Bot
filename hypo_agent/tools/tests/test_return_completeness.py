import pytest
from hypo_agent.schema import ToolInvocation, ToolCallDetail
from hypo_agent.tools import Tools


@pytest.mark.asyncio
@pytest.mark.parametrize("id,field", [("obj_00000000000000000000000001", "title"),
                                      ("qt_00000000000000000000000001", "text")])
async def test_archive_read_detail_keeps_full_item_including_title_or_original_words(ctx, active_delivery, id, field):
    node, delivery = active_delivery
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id="complete-read", name="archive.read", arguments={"id": id})
    result = await ctx.tools.invoke(node.id, call)
    entry = next(entry for entry in ctx.store.journal.list(trace_id=delivery.trace_id) if entry.action == "tool_call")
    detail = ToolCallDetail.model_validate(entry.detail)
    expected = (ctx.store.objects if field == "title" else ctx.store.quotes).require(id)
    assert detail.arguments == call.arguments and detail.result == result
    assert detail.result["item"]["data"][field] == getattr(expected, field)
    assert detail.result["item"]["data"] == expected.model_dump(mode="json")


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [False, True])
async def test_outbox_result_and_detail_keep_original_state_and_readable_verdict_reason(ctx, active_delivery, blocked):
    node, delivery = active_delivery
    ctx.config.current.gate.dry_run = False
    arguments = {"kind": "say" if blocked else "notify_owner", "target": (
        {"place": "sim_qq:project-group"} if blocked else {"owner_tier": "info"}),
        "content": [{"type": "text", "text": "项目校准已确认。"}],
        "extra_labels": [{"info_class": "money"}] if blocked else []}
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id="complete-send", name="outbox.send", arguments=arguments)
    result = await ctx.tools.invoke(node.id, call)
    request = ctx.store.sends.require(result["snd_id"])
    assert request.verdict and result == {"snd_id": request.id, "status": request.status, "reason": request.verdict.reason}
    assert result["status"] == ("blocked" if blocked else "sent") and result["reason"]
    entry = next(entry for entry in ctx.store.journal.list(trace_id=delivery.trace_id) if entry.action == "tool_call")
    detail = ToolCallDetail.model_validate(entry.detail)
    assert detail.arguments == arguments and detail.result == result
    request.status = "failed"
    request.verdict.reason = "后来变化的申请状态，不属于原调用结果"
    ctx.store.sends.put(request)
    assert await Tools(ctx).invoke(node.id, call) == result
    entries = [entry for entry in ctx.store.journal.list(trace_id=delivery.trace_id) if entry.action == "tool_call"]
    replay = ToolCallDetail.model_validate(entries[-1].detail)
    assert replay.duplicate and replay.result == result and replay.arguments == arguments
    assert len(ctx.store.sends.list(dlv_id=delivery.id)) == 1
