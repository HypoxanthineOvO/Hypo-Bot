import pytest
from hypo_agent.fakes import FakeSessions
from hypo_agent.schema import AgentError, Delivery, Label, new_id
from hypo_agent.runtime.tests.test_contract import settled


@pytest.mark.asyncio
async def test_tool_result_is_expanded_after_previous_call(ctx, monkeypatch):
    fake = ctx.runtime.backend
    fake.script = lambda node, delivery: [
        {"type": "text", "data": {"text": "先查询文件"}},
        {"type": "tool_call", "data": {"name": "capability.call", "arguments": {
            "capability_id": "project.files.get"}}},
        {"type": "text", "data": {"text": "再提交附件"}},
        {"type": "tool_call", "data": {"name": "outbox.send", "arguments": {
            "target": {"place": "$reply_place"}, "content": [{"type": "file",
            "file_id": "$tool_0.data.files.0.id"}]}}}]
    async def capability(call):
        call.status, call.result = "ok", {"files": [{"id": "fil_dynamic"}]}
        call.labels = [Label(info_class="project_file")]
        return call
    sent = []
    async def gate(request):
        sent.append(request)
        request.status = "dry_run"
        ctx.store.sends.put(request)
        return request
    monkeypatch.setattr(ctx.capability, "call", capability)
    monkeypatch.setattr(ctx.gate, "submit", gate)
    node = ctx.nodes.director()
    item = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id,
                    events=[], expect="reply", reply_place="console:owner")
    await ctx.runtime.deliver(item)
    try:
        assert (await settled(ctx, ctx.runtime, item)).status == "finished"
        assert len(sent) == 1 and sent[0].content[0].file_id == "fil_dynamic"
        ref = ctx.store.nodes.require(node.id).session_ref
        restored = FakeSessions(ctx.config.current.runtime.fixtures_dir, fake.path)
        events = [event async for event in restored.events(ref, 0)]
        assert events[3].data["arguments"]["content"][0]["file_id"] == "fil_dynamic"
        assert restored.sessions[ref]["tool_results"][item.id]["0"]["data"]["files"][0]["id"] == "fil_dynamic"
    finally:
        await ctx.runtime.stop()


@pytest.mark.parametrize("reference,message", [
    ("$tool_1.data.id", "尚未返回的工具步骤 1"),
    ("$tool_0.data.missing", "路径不存在：missing"),
    ("$tool_0.data.files.9.id", "路径不存在：9"),
    ("$tool_0", "格式不正确"),
])
def test_tool_result_reference_errors(tmp_path, reference, message):
    fake = FakeSessions("fixtures", tmp_path / "sessions.json")
    item = Delivery(id="dlv_test", trace_id="bat_test", node_id="nd_test", events=[], expect="note")
    with pytest.raises(AgentError, match=message):
        fake.expand(reference, item, {"0": {"data": {"files": [{"id": "fil_test"}]}}})
