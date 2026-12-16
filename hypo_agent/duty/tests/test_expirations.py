from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hypo_agent.schema import Ask, AskContext, Task


@pytest.fixture
def at(ctx, monkeypatch):
    instant = datetime(2026, 11, 18, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(ctx, "now", lambda: instant)
    ctx.config.current.schedule.items = []
    return instant


def put_ask(ctx, id, expires_at, status="open"):
    ctx.store.asks.put(Ask(id=id, code=1, trace_id="system", from_node="core",
        question="是否继续", context=AskContext(who="本人", where="控制台",
        quote="继续", guess="等待确认"), options=["同意", "拒绝"],
        urgency="now", expires_at=expires_at, status=status))


def put_task(ctx, id, at, status="running", due=None):
    task = Task(id=id, trace_id="system", owner_node="nd_ideas",
        title="整理想法", brief="保留原话", status=status, due=due, updated_at=at)
    ctx.store.tasks.put(task)
    return task


@pytest.mark.asyncio
async def test_only_open_due_asks_produce_idempotent_events(ctx, at):
    put_ask(ctx, "ask_due", at)
    put_ask(ctx, "ask_past", at - timedelta(seconds=1))
    put_ask(ctx, "ask_future", at + timedelta(seconds=1))
    put_ask(ctx, "ask_answered", at, "answered")
    put_ask(ctx, "ask_expired", at, "expired")
    await ctx.duty.run_once()
    await ctx.duty.run_once()
    events = ctx.store.events.list(kind="timer")
    assert {e.dedup_key for e in events} == {"ask_expire:ask_due", "ask_expire:ask_past"}
    assert events[0].payload == {"to": "core", "type": "ask_expire", "ask_id": "ask_due"}
    assert ctx.store.asks.require("ask_due").status == "open"


@pytest.mark.asyncio
async def test_unfinished_tasks_due_once_and_due_changes_get_new_key(ctx, at):
    for status in ("running", "waiting_owner", "waiting_other", "done", "failed", "timed_out"):
        put_task(ctx, "tsk_" + status, at, status, due=at)
    put_task(ctx, "tsk_no_due", at)
    put_task(ctx, "tsk_future", at, due=at + timedelta(seconds=1))
    await ctx.duty.run_once()
    await ctx.duty.run_once()
    events = ctx.store.events.list(kind="timer")
    assert len(events) == 3
    assert {e.payload["tsk_id"] for e in events} == {
        "tsk_running", "tsk_waiting_owner", "tsk_waiting_other"}
    assert all(e.payload["to"] == "nd_ideas" and e.payload["type"] == "task_due" for e in events)
    assert all(e.dedup_key == f"task_due:{e.payload['tsk_id']}:{at.isoformat()}" for e in events)
    task = ctx.store.tasks.require("tsk_running")
    task.due = at - timedelta(minutes=1)
    ctx.store.tasks.put(task)
    await ctx.duty.run_once()
    assert len(ctx.store.events.list(kind="timer")) == 4
    assert ctx.store.tasks.require("tsk_running").status == "running"
