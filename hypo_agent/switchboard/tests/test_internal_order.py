import asyncio
from unittest.mock import AsyncMock
import pytest
from hypo_agent.schema import AgentError
from hypo_agent.switchboard import build, routing
from .helpers import mock_effects, pump


def intent(ctx, trace):
    entries = ctx.store.journal.list(trace_id=trace, module="B4", action="route", limit=None)
    assert len(entries) == 1
    batch = ctx.store.batches.require(trace)
    assert batch.status == "closed" and batch.stage != "B4"
    return entries[0]


def effects(ctx, trace):
    first = intent(ctx, trace)
    for module, action in (("E1", "gate"), ("E3", "gate"), ("E4", "gate"), ("A4", "send")):
        entry = ctx.log(trace, module, action, "执行后续发送步骤")
        assert first.at <= entry.at


def ordered_once(ctx, trace):
    rows = ctx.store.journal.list(trace_id=trace, limit=None)
    routes = [j for j in rows if j.module == "B4" and j.action == "route"]
    assert len(routes) == 1
    assert all(rows.index(routes[0]) < rows.index(j) for j in rows
               if j.module.startswith("E") or j.module == "A4")


@pytest.mark.asyncio
async def test_core_route_is_recorded_before_handler_effects(ctx):
    mock_effects(ctx)
    async def handler(event):
        effects(ctx, event.bat_id)
    ctx.core_handlers["digest"] = handler
    event = await ctx.inbox.internal("timer", "test:core-order", {"to": "core", "type": "digest"})
    result = await pump(ctx, ctx.store.batches.require(event.bat_id))
    assert result.status == "done" and result.stage == "B4"
    ordered_once(ctx, result.id)


@pytest.mark.asyncio
async def test_node_route_is_recorded_before_delivery_creation_and_effects(ctx, monkeypatch):
    mock_effects(ctx)
    original = routing.Delivery
    def delivery(**kwargs):
        intent(ctx, kwargs["trace_id"])
        assert not ctx.store.deliveries.list(trace_id=kwargs["trace_id"])
        return original(**kwargs)
    monkeypatch.setattr(routing, "Delivery", delivery)
    async def deliver(item):
        effects(ctx, item.trace_id)
        return item
    ctx.runtime.deliver = AsyncMock(side_effect=deliver)
    event = await ctx.inbox.internal("timer", "test:node-order", {"to": "director", "type": "task_due"})
    result = await pump(ctx, ctx.store.batches.require(event.bat_id))
    assert result.status == "routed" and result.stage == "B4"
    ordered_once(ctx, result.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["core", "director"])
async def test_restart_after_route_intent_resumes_without_another_route(ctx, target):
    mock_effects(ctx)
    interrupted = False
    async def execute(item):
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise asyncio.CancelledError()
        effects(ctx, item.bat_id if target == "core" else item.trace_id)
        return item
    if target == "core":
        ctx.core_handlers["digest"] = execute
    else:
        ctx.runtime.deliver = AsyncMock(side_effect=execute)
    event = await ctx.inbox.internal("timer", f"test:restart-intent:{target}", {"to": target, "type": "digest"})
    with pytest.raises(asyncio.CancelledError):
        await pump(ctx, ctx.store.batches.require(event.bat_id))
    intent(ctx, event.bat_id)
    existing = ctx.store.deliveries.list(trace_id=event.bat_id)
    await ctx.switchboard.stop()
    ctx.switchboard = build(ctx)
    result = await pump(ctx, ctx.store.batches.require(event.bat_id))
    assert result.status == ("done" if target == "core" else "routed")
    assert [d.id for d in ctx.store.deliveries.list(trace_id=event.bat_id)] == [d.id for d in existing]
    ordered_once(ctx, result.id)


@pytest.mark.asyncio
async def test_exhausted_handler_keeps_route_then_failure_records(ctx):
    mock_effects(ctx)
    ctx.config.current.runtime.retries = 1
    ctx.config.current.runtime.retry_interval_s = 0
    handler = AsyncMock(side_effect=AgentError("unavailable", "暂不可用", True))
    ctx.core_handlers["digest"] = handler
    event = await ctx.inbox.internal("timer", "test:exhausted-intent", {"to": "core", "type": "digest"})
    result = await pump(ctx, ctx.store.batches.require(event.bat_id))
    assert result.status == "failed" and result.attempts == 2 and handler.await_count == 2
    rows = ctx.store.journal.list(trace_id=event.bat_id, module="B4", limit=None)
    assert [(j.action, j.outcome) for j in rows] == [("route", "ok"), ("error", "failed"), ("error", "failed")]
