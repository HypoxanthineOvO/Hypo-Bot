"""值班的触发先于收信；冻结时钟也不能颠倒因果顺序。"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hypo_agent.schema import Ask, AskContext, Task


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, summary", [
    ("digest", "晚间汇总的时间到了"),
    ("ask_expire", "请示 #3 到期了，没有等到答复"),
    ("task_due", "任务到期：整理想法"),
])
async def test_trigger_precedes_inbox_and_batch_under_frozen_clock(ctx, monkeypatch, kind, summary):
    instant = datetime(2026, 11, 18, 23, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr(ctx, "now", lambda: instant)
    if kind != "digest":
        ctx.config.current.schedule.items = []
    if kind == "ask_expire":
        ctx.store.asks.put(Ask(id="ask_order", code=3, trace_id="system", from_node="core",
            question="是否继续", context=AskContext(who="本人", where="控制台",
            quote="继续", guess="等待确认"), options=["同意", "拒绝"],
            urgency="now", expires_at=instant))
    elif kind == "task_due":
        ctx.store.tasks.put(Task(id="tsk_order", trace_id="system",
            owner_node=ctx.nodes.director().id, title="整理想法", brief="保留原话",
            status="running", due=instant, updated_at=instant))
    await ctx.duty.run_once()
    event, = ctx.store.events.list(kind="timer")
    journal = ctx.store.journal.list(trace_id=event.bat_id)
    trigger, = [entry for entry in journal if entry.module == "G1"]
    assert trigger.summary == summary
    assert trigger.evt_id == event.id
    assert trigger.at == instant - timedelta(microseconds=1)
    receipt = [entry for entry in journal if entry.module in {"A3", "B5"}]
    assert {entry.module for entry in receipt} == {"A3", "B5"}
    assert all(entry.at == instant for entry in receipt)
    ordered = sorted(journal, key=lambda entry: (entry.at, entry.id))
    assert all(ordered.index(trigger) < ordered.index(entry) for entry in receipt)
    assert all(trigger.at < entry.at for entry in receipt)
    await ctx.duty.run_once()
    repeated = ctx.store.journal.list(trace_id=event.bat_id)
    assert sum(entry.module == "G1" for entry in repeated) == 1
