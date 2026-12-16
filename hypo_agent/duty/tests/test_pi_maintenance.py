import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hypo_agent.schema import NodeCard


SHANGHAI = ZoneInfo("Asia/Shanghai")


@pytest.mark.asyncio
async def test_duty_rebuilds_idle_pi_node_on_usage_ratio_and_daily_schedule(ctx, monkeypatch):
    ctx.config.current.runtime.backend = "pi"
    ctx.config.current.runtime.pi_acp_rebuild_ratio = 0.60
    ctx.config.current.runtime.pi_acp_nightly_rebuild_hour = 4
    ctx.config.current.schedule.items = []

    idle_node = NodeCard(id="nd_idle", name="空闲节点", kind="director", scope="全局", session_ref="pi_" + "a" * 32)
    busy_node = NodeCard(id="nd_busy", name="忙碌节点", kind="manager", scope="事务", session_ref="pi_" + "b" * 32)
    ctx.store.nodes.put(idle_node)
    ctx.store.nodes.put(busy_node)

    now_holder = {"value": datetime(2026, 11, 23, 15, 0, tzinfo=SHANGHAI)}
    monkeypatch.setattr(ctx, "now", lambda: now_holder["value"])

    statuses = {
        idle_node.session_ref: {"status": "idle", "context_usage": {"used": 650, "size": 1000, "ratio": 0.65}},
        busy_node.session_ref: {"status": "busy", "context_usage": {"used": 900, "size": 1000, "ratio": 0.90}},
    }
    rebuilt = []
    fail_rebuild = False

    async def status_detail(ref):
        return statuses[ref]

    async def status(ref):
        return (await status_detail(ref))["status"]

    async def fake_rebuild(node, _bootstrap):
        await asyncio.sleep(0)
        if fail_rebuild:
            raise ConnectionError
        new_ref = f"pi_{len(rebuilt) + 1:032x}"
        rebuilt.append((node.id, new_ref))
        statuses[new_ref] = {"status": "idle", "context_usage": {"used": 0, "size": 1000, "ratio": 0.0}}
        current = ctx.store.nodes.get(node.id)
        current.session_ref = new_ref
        ctx.store.nodes.put(current)
        return new_ref

    monkeypatch.setattr(ctx.runtime, "backend", SimpleNamespace(status=status, status_detail=status_detail))
    monkeypatch.setattr(ctx.runtime, "rebuild", fake_rebuild)

    # 1. Idle node above 0.60 triggers rebuild; busy node above 0.90 is skipped.
    await ctx.duty.run_once()
    assert [item[0] for item in rebuilt] == ["nd_idle"]

    now_holder["value"] = datetime(2026, 11, 24, 4, tzinfo=SHANGHAI)
    await ctx.duty.schedules(now_holder["value"])
    event, = ctx.store.events.list(kind="timer")
    assert event.dedup_key == "sched:builtin:session_unload:2026-11-24T04:00:00+08:00"
    await asyncio.gather(
        ctx.switchboard.run_one(ctx.store.batches.require(event.bat_id)),
        ctx.duty.maintain_pi_sessions(now_holder["value"]),
    )
    await ctx.duty.run_once()
    assert [item[0] for item in rebuilt] == ["nd_idle", "nd_idle"]
    assert ctx.store.nodes.require(busy_node.id).session_ref == busy_node.session_ref

    # The same night, even inside the scheduled hour, context usage can trigger a separate rebuild.
    statuses[rebuilt[-1][1]]["context_usage"]["ratio"] = 0.60
    await ctx.duty.maintain_pi_sessions(now_holder["value"])
    assert [item[0] for item in rebuilt] == ["nd_idle", "nd_idle", "nd_idle"]
    assert await ctx.runtime.rotate_idle_sessions() == {
        "rotated": [], "skipped_busy": [busy_node.id], "failed": [],
    }

    # Replaying yesterday's event must not consume the next night's rotation.
    now_holder["value"] += timedelta(days=1)
    await ctx.duty.dispatch_session_unload(event)
    assert len(rebuilt) == 3
    fail_rebuild = True
    await ctx.duty.maintain_pi_sessions(now_holder["value"])
    fail_rebuild = False
    await ctx.duty.dispatch_session_unload(event)
    assert len(rebuilt) == 3
    await ctx.duty.maintain_pi_sessions(now_holder["value"])
    assert [item[0] for item in rebuilt] == ["nd_idle"] * 4
