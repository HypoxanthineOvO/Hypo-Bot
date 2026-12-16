import asyncio
import pytest
from hypo_agent.runtime import Runtime
from hypo_agent.runtime.tests.test_contract import delivery, settled
from hypo_agent.schema import DeliverDetail, SessionEvent, ToolCallDetail


@pytest.mark.asyncio
async def test_queue_time_survives_runtime_restart_and_legacy_wait_stays_unknown(ctx):
    first = delivery(ctx, ctx.nodes.director())
    await ctx.runtime.deliver(first)
    await ctx.runtime.stop()
    ctx.clock_offset_s += .2
    ctx.runtime = Runtime(ctx)
    try:
        assert (await settled(ctx, ctx.runtime, first)).status == "finished"
        entries = ctx.store.journal.list(trace_id=first.trace_id)
        values = [DeliverDetail.model_validate(entry.detail) for entry in entries if entry.module == "D4"]
        assert values[-1].queued_ms >= 200
        legacy = delivery(ctx, ctx.nodes.director())
        ctx.store.deliveries.put(legacy)
        await ctx.runtime._execute(legacy)
        values = [DeliverDetail.model_validate(entry.detail) for entry in ctx.store.journal.list(
            trace_id=legacy.trace_id) if entry.module == "D4"]
        assert values and all(value.queued_ms is None for value in values)
    finally:
        await ctx.runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_timeout_cancel_and_rebuild_records_have_actual_delivery_details(ctx, monkeypatch, cancelled):
    runtime = ctx.runtime
    item = delivery(ctx, ctx.nodes.director())
    runtime.backend.cancel_result = "unsupported"
    async def stalled(*args):
        await asyncio.sleep(1)
        if False:
            yield None
    monkeypatch.setattr(runtime, "events", stalled)
    ctx.config.current.runtime.delivery_timeout_s = 2 if cancelled else .02
    try:
        await runtime.deliver(item)
        if cancelled:
            for _ in range(100):
                if ctx.store.deliveries.require(item.id).status == "submitted":
                    break
                await asyncio.sleep(.001)
            await runtime.cancel(ctx.store.nodes.require(item.node_id).session_ref, item.id)
        else:
            await settled(ctx, runtime, item)
        expected = "cancelled" if cancelled else "failed"
        values = [DeliverDetail.model_validate(entry.detail) for entry in ctx.store.journal.list(
            trace_id=item.trace_id) if entry.module == "D4" and entry.action == "deliver"]
        assert values[-1].status == expected and values[-1].error
        assert len([value for value in values if value.status == expected]) >= 3
        assert all(value.dlv_id == item.id and value.node.id == item.node_id and value.node.name
                   and value.expect == item.expect for value in values)
    finally:
        await runtime.stop()


@pytest.mark.asyncio
async def test_malformed_tool_call_still_has_valid_details_without_secrets(ctx):
    node = ctx.nodes.director()
    item = delivery(ctx, node)
    item.status = "submitted"
    ctx.store.deliveries.put(item)
    ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    async def events(*args):
        yield SessionEvent(session_ref=ref, seq=1, type="tool_call", dlv_id=item.id,
                           data={"name": "task.open", "arguments": {"token": "never-logged", "account": "private-invalid"}})
    ctx.runtime.events = events
    await ctx.runtime._consume(ref, node.id)
    entry = ctx.store.journal.list(trace_id=item.trace_id)[0]
    value = ToolCallDetail.model_validate(entry.detail)
    assert value.error.code == "invalid_request" and "格式不正确" in str(value.result)
    assert "never-logged" not in str(value) and value.latency_ms == entry.duration_ms
    assert value.arguments["account"] == "未登记的账号" and "private-invalid" not in str(value)
