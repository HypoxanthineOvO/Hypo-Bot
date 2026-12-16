import pytest
from hypo_agent.schema import AgentError


@pytest.mark.asyncio
async def test_recovered_tool_result_feeds_next_script_step(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    # This script resumes a task without promising a reply to the original console conversation.
    delivery.expect = "task"
    ctx.store.deliveries.put(delivery)
    fake = ctx.runtime.backend
    fake.script = lambda *args: [
        {"type": "tool_call", "data": {"name": "capability.call", "arguments": {
            "capability_id": "project.files.get"}}},
        {"type": "tool_call", "data": {"name": "outbox.send", "arguments": {
            "target": {"owner_tier": "info"}, "content": [{"type": "file",
            "file_id": "$tool_0.data.files.0.id"}]}}}]
    effects, sent = [], []
    async def interrupted_capability(call):
        effects.append(call.id)
        call.status = "running"
        ctx.store.cap_calls.put(call)
        return call
    async def submit(request):
        request.status = "dry_run"
        ctx.store.sends.put(request)
        sent.append(request)
        return request
    monkeypatch.setattr(ctx.capability, "call", interrupted_capability)
    monkeypatch.setattr(ctx.gate, "submit", submit)
    ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    await ctx.runtime.submit(ref, delivery)
    with pytest.raises(AgentError) as exc:
        await ctx.runtime._consume(ref, node.id)
    assert exc.value.error.retryable
    assert ctx.store.session_cursors.get(ref) is None
    assert not fake.sessions[ref].get("tool_results")
    call = ctx.store.cap_calls.require(effects[0])
    call.status, call.result = "ok", {"files": [{"id": "fil_recovered"}]}
    ctx.store.cap_calls.put(call)
    await ctx.runtime._consume(ref, node.id)
    assert len(effects) == 1 and len(sent) == 1
    assert sent[0].content[0].file_id == "fil_recovered"
    assert ctx.store.deliveries.require(delivery.id).status == "finished"
