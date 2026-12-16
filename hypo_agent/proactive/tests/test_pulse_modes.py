from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hypo_agent.config.models import PulseConfig
from hypo_agent.duty import DEFAULT_DIRECTOR_RECAP_PROMPT, SHANGHAI, Duty
from hypo_agent.proactive.llm import LlmResponse
from hypo_agent.proactive.pulse import (
    CHECKPOINT_RECONCILE_SYSTEM,
    PULSE_INCREMENTAL_SYSTEM,
    SYSTEM,
    run_pulse,
    select_system_prompt,
)
from hypo_agent.proactive.state import State
from hypo_agent.schema import Event


def test_pulse_modes_have_distinct_instructions():
    pulse = select_system_prompt("pulse")
    checkpoint = select_system_prompt("checkpoint")

    assert pulse == PULSE_INCREMENTAL_SYSTEM
    assert checkpoint == CHECKPOINT_RECONCILE_SYSTEM == select_system_prompt("recap")
    assert SYSTEM in (pulse, checkpoint)
    assert pulse != checkpoint
    assert "日常开发、调试和服务修复留在编程会话" in pulse
    assert "coding_session_id" in pulse and "ops:coding" in pulse
    assert "信息不确定时保留原状态和 notes" in pulse
    assert "跨会话核对" in checkpoint and "过去 7 天" in checkpoint
    assert "project" in checkpoint and "recently_asked" in checkpoint


@pytest.mark.parametrize(("job", "mode_args", "expected_ids"), [
    ("pulse", {}, ["late", "new"]),
    ("checkpoint", {"checkpoint": True}, ["old", "late", "new"]),
    ("recap", {"recap": True}, ["old", "late", "new"]),
])
async def test_run_pulse_uses_mode_prompt_and_message_window(ctx, tmp_path, job, mode_args, expected_ids):
    at = datetime(2026, 11, 24, 15, tzinfo=timezone.utc)
    config = PulseConfig(enabled=True, state_db_path=str(tmp_path / "pulse.db"), lookback_minutes=75)
    State(config.state_db_path).advance(job, at - timedelta(hours=1))
    for key, occurred_ago, received_ago in [("old", 70, 70), ("late", 65, 55), ("new", 50, 50)]:
        ctx.store.events.put(Event(
            id=f"evt_{key}", kind="message", dedup_key=f"msg:{key}", bat_id="bat_pulse",
            occurred_at=at - timedelta(minutes=occurred_ago), received_at=at - timedelta(minutes=received_ago),
            channel_id="console", content=[{"type": "text", "text": key}],
        ))
    works = SimpleNamespace(plan=lambda: (0, {"projects": [], "tasks": [], "events": [], "deadlines": []}))
    model = AsyncMock(return_value=LlmResponse('{"owner_state":{}}', "test/plan", "test"))

    result = await run_pulse(config, {}, dry_run=True, works=works, core_path=ctx.store.path / "core.db",
                             model_invoke=model, at=at, **mode_args)

    assert result["mode"] == job
    assert model.call_args.args[2] == select_system_prompt(job)
    assert [event["text"] for event in json.loads(model.call_args.args[3])["events"]] == expected_ids


def test_director_recap_writes_back_before_sending_one_summary(ctx):
    pulse = ctx.config.current.proactive.pulse
    pulse.enabled = True
    pulse.recap_mode = "director_agent"
    recap, = [item for item in ctx.duty.schedule_items() if item.id == "builtin:director_recap"]

    assert recap.cron == "0 23 * * *" and recap.to == "director"
    assert recap.payload["prompt"] == DEFAULT_DIRECTOR_RECAP_PROMPT
    audit, report = recap.payload["prompt"].split("第二阶段", 1)

    assert "第一阶段" in audit
    for capability in ("context.messages", "context.notices", "works.agenda.overview", "works.projects.list",
                       "archive.search", "works.tasks.upsert", "works.events.upsert", "works.deadlines.upsert",
                       "works.items.complete"):
        assert capability in audit
    assert "include_overdue_days=7" in audit and "digest" in audit
    assert "date_to=后14天" in audit
    assert "notes" in audit and "abandoned=True" in audit and "done=False" in audit
    assert "不要派工后不等结果就提前进入汇报阶段" in audit
    assert "已完成主体产出或交付" in audit
    assert "有望今晚收尾的事项" in audit
    assert "写回完成后" in report and "digest" in report
    assert "一次 outbox.send" in report and "今日收口 + 明日重点" in report
    assert "kind=notify_owner" in report and "target.owner_tier=info" in report
    assert "一并汇总" in report

    pulse_prompt = select_system_prompt("pulse")
    assert "已完成主体产出的制作任务" in pulse_prompt


def test_duty_registers_session_unload(ctx):
    unload, = [item for item in Duty(ctx).schedule_items() if item.id == "builtin:session_unload"]

    assert unload.cron == "0 4 * * *" and unload.to == "core" and unload.tz == "Asia/Shanghai"
    assert unload.payload == {"type": "session_unload"}


@pytest.mark.parametrize("has_rotation", [True, False])
async def test_session_unload_timer_routes_to_runtime_when_available(ctx, monkeypatch, has_rotation):
    at = datetime(2026, 11, 25, 4, tzinfo=SHANGHAI)
    monkeypatch.setattr(ctx, "now", lambda: at)
    rotate = AsyncMock() if has_rotation else None
    monkeypatch.setattr(ctx.runtime, "rotate_idle_sessions", rotate, raising=False)

    await ctx.duty.schedules(at)
    await ctx.duty.schedules(at)
    event, = ctx.store.events.list(kind="timer")
    assert event.dedup_key == "sched:builtin:session_unload:2026-11-25T04:00:00+08:00"
    assert event.payload == {"to": "core", "type": "session_unload"}
    await ctx.switchboard.run_one(ctx.store.batches.require(event.bat_id))

    assert ctx.store.batches.require(event.bat_id).status == "done"
    entries = ctx.store.journal.list(trace_id=event.bat_id, module="G1")
    if has_rotation:
        rotate.assert_awaited_once_with(now=at)
        assert any(entry.summary == "空闲会话卸载完成" for entry in entries)
    else:
        assert any(entry.outcome == "skipped" for entry in entries)
