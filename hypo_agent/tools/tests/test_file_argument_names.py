import copy
import pytest
from hypo_agent.schema import ToolInvocation, ToolCallDetail
from hypo_agent.tools import Tools


@pytest.mark.asyncio
async def test_file_name_is_added_only_to_tool_journal_argument_copy(ctx, active_delivery):
    node, delivery = active_delivery
    read = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="get-file-name",
        name="capability.call", arguments={"capability_id": "project.files.get"}))
    file = ctx.store.files.require(read["data"]["files"][0]["id"])
    arguments = {"kind": "file", "target": {"owner_tier": "info"},
                 "content": [{"type": "file", "file_id": file.id}]}
    before = copy.deepcopy(arguments)
    call = ToolInvocation(dlv_id=delivery.id, tool_call_id="send-file-name", name="outbox.send", arguments=arguments)
    result = await ctx.tools.invoke(node.id, call)
    entry = next(entry for entry in ctx.store.journal.list(trace_id=delivery.trace_id)
                 if entry.action == "tool_call" and entry.detail["tool_name"] == "outbox.send")
    detail = ToolCallDetail.model_validate(entry.detail)
    assert detail.arguments["content"] == [{"type": "file", "file_id": file.id, "name": file.name}]
    assert call.arguments == before and arguments == before
    request = ctx.store.sends.require(result["snd_id"])
    assert request.content[0].model_dump(exclude_none=True) == before["content"][0]
    assert detail.result == result and "name" not in result
    assert await Tools(ctx).invoke(node.id, call) == result
    assert len(ctx.store.sends.list(dlv_id=delivery.id)) == 1
    entries = [entry for entry in ctx.store.journal.list(trace_id=delivery.trace_id)
               if entry.action == "tool_call" and entry.detail["tool_name"] == "outbox.send"]
    assert entries[-1].detail["duplicate"] and entries[-1].detail["arguments"] == detail.arguments
