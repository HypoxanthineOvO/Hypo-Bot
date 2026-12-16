from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import asyncio
import shutil

import pytest
import yaml

from hypo_agent.duty import build
from hypo_agent.schema import ScheduleState

TZ = ZoneInfo("Asia/Shanghai")


@pytest.fixture
def clock(ctx, monkeypatch):
    value = [datetime(2026, 11, 18, 23, 29, tzinfo=TZ)]
    monkeypatch.setattr(ctx, "now", lambda: value[0])
    return value


def timer_events(ctx):
    return ctx.store.events.list(kind="timer")


@pytest.mark.asyncio
async def test_exact_due_and_repeated_checks(ctx, clock):
    await ctx.duty.run_once()
    state = ctx.store.schedule_state.require("nightly_digest")
    assert state.next_at == clock[0] + timedelta(minutes=1)
    assert timer_events(ctx) == []
    clock[0] = state.next_at
    await asyncio.gather(*(ctx.duty.run_once() for _ in range(3)))
    assert len(timer_events(ctx)) == 1
    event = timer_events(ctx)[0]
    assert event.dedup_key == "sched:nightly_digest:2026-11-18T23:30:00+08:00"
    assert event.payload == {"to": "core", "type": "digest"}
    assert ctx.store.schedule_state.require("nightly_digest").last_at == clock[0]


@pytest.mark.asyncio
async def test_starting_on_due_time_fires(ctx, clock):
    clock[0] += timedelta(minutes=1)
    await ctx.duty.run_once()
    assert len(timer_events(ctx)) == 1


@pytest.mark.asyncio
async def test_restart_catches_only_latest_missed_occurrence(ctx, clock):
    await ctx.duty.run_once()
    clock[0] += timedelta(days=4, hours=1)
    duty = build(ctx)
    await duty.run_once()
    await build(ctx).run_once()
    assert [e.dedup_key for e in timer_events(ctx)] == [
        "sched:nightly_digest:2026-11-22T23:30:00+08:00",
        "sched:builtin:session_unload:2026-11-22T04:00:00+08:00",
    ]
    assert ctx.store.schedule_state.require("nightly_digest").next_at > clock[0]


@pytest.mark.asyncio
async def test_pending_state_replay_uses_inbox_dedup(ctx, clock):
    await ctx.duty.run_once()
    pending = ctx.store.schedule_state.require("nightly_digest")
    clock[0] = pending.next_at
    await ctx.duty.run_once()
    ctx.store.schedule_state.put(pending)
    await build(ctx).run_once()
    assert len(timer_events(ctx)) == 1


@pytest.mark.asyncio
async def test_hot_reload_add_delete_change_and_restart(ctx, clock, tmp_path):
    config_dir = tmp_path / "config"
    shutil.copytree(ctx.config.directory, config_dir)
    ctx.config.directory = config_dir
    await ctx.duty.run_once()
    items = [{"id": "new_timer", "cron": "31 23 * * *", "tz": "Asia/Shanghai",
              "to": "director", "payload": {"note": "整理"}}]
    path = config_dir / "schedule.yaml"
    path.write_text(yaml.safe_dump({"items": items}))
    assert ctx.config.reload()
    await ctx.duty.run_once()
    assert ctx.store.schedule_state.get("nightly_digest") is None
    assert ctx.store.schedule_state.require("new_timer").next_at.minute == 31
    items[0]["cron"] = "32 23 * * *"
    items[0]["payload"] = {"type": "review", "note": "核对"}
    path.write_text(yaml.safe_dump({"items": items}))
    assert ctx.config.reload()
    await build(ctx).run_once()
    state = ctx.store.schedule_state.require("new_timer")
    assert state.cron == "32 23 * * *" and state.next_at.minute == 32
    clock[0] = state.next_at
    await ctx.duty.run_once()
    assert timer_events(ctx)[0].payload == {
        "to": "director", "type": "review", "note": "核对"}
    path.write_text("items: []\n")
    assert ctx.config.reload()
    await ctx.duty.run_once()
    assert [state.id for state in ctx.store.schedule_state.list()] == ["builtin:session_unload"]


@pytest.mark.asyncio
async def test_default_type_and_configured_timezone(ctx, clock):
    item = ctx.config.current.schedule.items[0]
    item.cron, item.tz, item.to = "30 15 * * *", "UTC", "director"
    item.payload = {"note": "整理", "to": "不能覆盖配置收件方"}
    await ctx.duty.run_once()
    clock[0] += timedelta(minutes=1)
    await ctx.duty.run_once()
    assert timer_events(ctx)[0].dedup_key.endswith("2026-11-18T23:30:00+08:00")
    assert timer_events(ctx)[0].payload == {
        "note": "整理", "to": "director", "type": "schedule"}


@pytest.mark.asyncio
async def test_legacy_state_preserves_pending_fire(ctx, clock):
    ctx.store.schedule_state.put(ScheduleState(id="nightly_digest",
        next_at=clock[0] - timedelta(days=2)))
    await ctx.duty.run_once()
    state = ctx.store.schedule_state.require("nightly_digest")
    assert state.cron == "30 23 * * *" and state.tz == "Asia/Shanghai"
    assert timer_events(ctx)[0].dedup_key.endswith("2026-11-17T23:30:00+08:00")


@pytest.mark.asyncio
async def test_first_fire_inbox_failure_preserves_intent(ctx, clock, monkeypatch):
    clock[0] += timedelta(minutes=1)
    original = ctx.inbox.internal

    async def unavailable(*args):
        raise ConnectionError("测试信箱故障")

    monkeypatch.setattr(ctx.inbox, "internal", unavailable)
    with pytest.raises(ConnectionError):
        await ctx.duty.run_once()
    assert ctx.store.schedule_state.require("nightly_digest").next_at == clock[0]
    clock[0] += timedelta(seconds=30)
    monkeypatch.setattr(ctx.inbox, "internal", original)
    await build(ctx).run_once()
    assert len(timer_events(ctx)) == 1
    assert timer_events(ctx)[0].dedup_key.endswith("2026-11-18T23:30:00+08:00")


@pytest.mark.asyncio
async def test_replay_after_payload_reload_keeps_original_event(ctx, clock, monkeypatch):
    await ctx.duty.run_once()
    pending = ctx.store.schedule_state.require("nightly_digest")
    clock[0] = pending.next_at
    await ctx.duty.run_once()
    ctx.store.schedule_state.put(pending)
    ctx.config.current.schedule.items[0].payload = {"type": "changed"}

    async def unexpected(*args):
        pytest.fail("已写入信箱的事件不应重新提交")

    monkeypatch.setattr(ctx.inbox, "internal", unexpected)
    await build(ctx).run_once()
    assert timer_events(ctx)[0].payload["type"] == "digest"
    assert ctx.store.schedule_state.require("nightly_digest").next_at > clock[0]


async def test_runtime_timezone_drives_schedule_and_recap_prompt(ctx):
    from hypo_agent.config.runtime import Schedule

    ctx.config.current.runtime.timezone = "Europe/Paris"
    directory = ctx.config.directory / "prompts"
    (directory / "recap.md").write_text("定制复盘说明", encoding="utf-8")
    ctx.config.current.schedule.items = [
        Schedule(id="recap", cron="0 9 * * *", to="director", payload={"type": "director_recap"}),
    ]
    local = datetime(2026, 8, 3, 9, 0, tzinfo=ctx.timezone())
    assert ctx.now().tzinfo.key == "Europe/Paris"
    await ctx.duty.schedules(local)
    event, = ctx.store.events.list(kind="timer")
    assert event.payload["prompt"] == "定制复盘说明"
    assert ctx.store.schedule_state.get("recap").tz == "Europe/Paris"
