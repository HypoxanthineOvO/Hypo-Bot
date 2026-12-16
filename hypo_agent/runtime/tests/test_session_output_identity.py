import pytest
from hypo_agent.schema import SessionOutputDetail
from hypo_agent.runtime.tests.test_contract import runtime, delivery, settled


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_each_session_output_declares_actual_backend_and_impl(ctx, runtime, failed):
    runtime.test_fake.script = lambda *args: [
        {"type": "text", "data": {"text": "完整会话输出"}},
        *([{"type": "error", "data": {"text": "本轮未完成"}}] if failed else [])]
    node = ctx.nodes.director()
    item = delivery(ctx, node)
    try:
        await runtime.deliver(item)
        await settled(ctx, runtime, item)
        await runtime.workers[node.id]
        entries = [entry for entry in ctx.store.journal.list(trace_id=item.trace_id)
                   if entry.action == "session_output"]
        details = [SessionOutputDetail.model_validate(entry.detail) for entry in entries]
        expected = "fake"
        assert [detail.type for detail in details] == (["text", "error", "turn_end"] if failed
                                                       else ["text", "turn_end"])
        assert all(detail.kind == "session_output" and detail.backend == expected
                   and detail.impl == ("fake" if expected == "fake" else "real") for detail in details)
        assert [detail.seq for detail in details] == list(range(1, len(details) + 1))
        assert details[0].text == "完整会话输出" and details[-1].text is None
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_observed_mcp_tool_event_and_turn_end_keep_backend_identity(ctx, runtime):
    runtime.test_fake.script = lambda *args: [{"type": "tool_call", "data": {
        "name": "task.open", "arguments": {"title": "记录任务", "brief": "只执行一次"}}}]
    node = ctx.nodes.director()
    item = delivery(ctx, node)
    await runtime.deliver(item)
    await settled(ctx, runtime, item)
    await runtime.workers[node.id]
    details = [SessionOutputDetail.model_validate(entry.detail) for entry in ctx.store.journal.list(
        trace_id=item.trace_id) if entry.action == "session_output"]
    expected = "fake"
    assert [detail.type for detail in details] == (["turn_end"] if expected == "fake" else ["tool_call", "turn_end"])
    assert all(detail.backend == expected and detail.impl == ("fake" if expected == "fake" else "real")
               for detail in details)
    assert len(ctx.store.tasks.list()) == 1
