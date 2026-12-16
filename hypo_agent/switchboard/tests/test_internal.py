from unittest.mock import AsyncMock
import pytest
from hypo_agent.schema import Task
from .helpers import mock_effects, pump


def only_route(ctx, batch):
    rows = [j for j in ctx.store.journal.list(trace_id=batch.id)
            if j.module in ("A2", "B1", "B2", "B3", "B4")]
    assert len(rows) == 1 and rows[0].module == "B4" and rows[0].action == "route"
    assert batch.tags.person.person_id is None and not batch.tags.person.known
    assert not batch.tags.from_owner and not batch.tags.to_assistant
    assert batch.tags.matter.category == "unknown" and not batch.tags.owner_node
    return rows[0].summary


@pytest.mark.asyncio
async def test_core_handler_and_unknown_type_fallback(ctx):
    mock_effects(ctx)
    ctx.judge.set_available(False)
    handler = AsyncMock()
    ctx.core_handlers["digest"] = handler
    event = await ctx.inbox.internal("timer", "test:core", {"to": "core", "type": "digest"})
    result = await pump(ctx, ctx.store.batches.require(event.bat_id))
    assert result.status == "done" and result.tags.route.action == "record_only"
    assert only_route(ctx, result) == "内部事件：晚间汇总到点，交核心程序处理"
    handler.assert_awaited_once()
    assert not ctx.runtime.deliver.called
    unknown = await ctx.inbox.internal("timer", "test:unknown", {"to": "core", "type": "unknown"})
    result = await pump(ctx, ctx.store.batches.require(unknown.bat_id))
    assert result.tags.route.action == "director" and result.status == "routed"
    assert only_route(ctx, result).endswith("，交给主任")
    assert ctx.runtime.deliver.call_args.args[0].expect == "note"


@pytest.mark.asyncio
async def test_task_report_routes_to_registered_owner_or_director(ctx):
    mock_effects(ctx)
    node = next(n for n in ctx.store.nodes.list() if n.kind == "manager")
    task = Task(id="tsk_test", trace_id="bat_original", owner_node=node.id, title="测试任务",
                brief="测试", status="running", updated_at=ctx.now())
    ctx.store.tasks.put(task)
    for id, expected in ((task.id, node.id), ("tsk_unknown", ctx.nodes.director().id)):
        event = await ctx.inbox.internal("task_report", f"test:{id}",
            {"to": "director", "type": "task_report", "tsk_id": id, "expect": "note"})
        result = await pump(ctx, ctx.store.batches.require(event.bat_id))
        assert result.tags.route.node_id == expected
        assert only_route(ctx, result).startswith("内部事件：任务回报，交给")
        assert ctx.runtime.deliver.call_args.args[0].node_id == expected
