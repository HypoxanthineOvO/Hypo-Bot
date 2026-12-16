from unittest.mock import AsyncMock, Mock
import pytest
from hypo_agent.schema import Ask, AskContext, AgentError
from hypo_agent.switchboard import processing
from .helpers import mock_effects, pump
from .test_internal import only_route


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", [None, "A2", "B1", "B2", "B3"])
async def test_internal_expiry_skips_all_message_steps_even_after_restart(ctx, monkeypatch, stage):
    mock_effects(ctx)
    trap = AsyncMock(side_effect=AssertionError("内部事件不该经过消息步骤"))
    for name in ("transcribe", "matter", "ownership"):
        monkeypatch.setattr(processing, name, trap)
    recognize = Mock(side_effect=AssertionError("内部事件没有发言人"))
    monkeypatch.setattr(processing, "recognize", recognize)
    ctx.judge.judge = trap
    ask = Ask(id="ask_internal", code=3, trace_id="bat_source", from_node=ctx.nodes.director().id,
        question="同意吗", context=AskContext(who="测试", where="控制台", quote="测试", guess="测试"),
        options=["同意", "拒绝"], urgency="now", expires_at=ctx.now())
    ctx.store.asks.put(ask)
    ctx.core_handlers["ask_expire"] = AsyncMock()
    event = await ctx.inbox.internal("timer", f"test:expiry:{stage}",
        {"to": "core", "type": "ask_expire", "ask_id": ask.id})
    batch = ctx.store.batches.require(event.bat_id)
    batch.stage = stage
    ctx.store.batches.put(batch)
    result = await pump(ctx, batch)
    assert only_route(ctx, result) == "内部事件：请示 #3 到期，交核心程序处理"
    assert not trap.called and not recognize.called


@pytest.mark.asyncio
async def test_task_due_names_actual_destination_without_matter_records(ctx):
    mock_effects(ctx)
    node = ctx.store.nodes.require("nd_00000000000000000000000002")
    event = await ctx.inbox.internal("timer", "test:task-due",
        {"to": node.id, "type": "task_due", "tsk_id": "tsk_due"})
    result = await pump(ctx, ctx.store.batches.require(event.bat_id))
    assert only_route(ctx, result) == "内部事件：任务到期，交给 GPU 模拟器项目"
    assert result.tags.route.node_id == node.id


@pytest.mark.asyncio
async def test_internal_handler_failure_retries_as_b4_not_waiting_judge(ctx):
    mock_effects(ctx)
    ctx.config.current.runtime.retry_interval_s = 0
    ctx.core_handlers["digest"] = AsyncMock(side_effect=[AgentError("unavailable", "暂不可用", True), None])
    event = await ctx.inbox.internal("timer", "test:internal-retry", {"to": "core", "type": "digest"})
    result = await pump(ctx, ctx.store.batches.require(event.bat_id))
    assert result.status == "done" and result.attempts == 1
    rows = [j for j in ctx.store.journal.list(trace_id=result.id) if j.module in ("A2", "B1", "B2", "B3", "B4")]
    assert [(j.module, j.action) for j in rows] == [("B4", "route"), ("B4", "error")]
