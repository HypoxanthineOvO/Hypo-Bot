from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from hypo_agent.ops_notify import DeliveryResult
from hypo_agent.config.models import PulseConfig
from hypo_agent.console.ops_events import ingest_ops_event
from hypo_agent.proactive.llm import LlmResponse
from hypo_agent.proactive.pulse import recent_signals, run_pulse
from hypo_agent.proactive.state import OWNER_STATE_KEY, State
from hypo_agent.schema import OpsEventRequest


AT = datetime(2026, 11, 26, 14, tzinfo=timezone.utc)


def archive(ctx, monkeypatch, minutes_ago, key, *, topic="home", text=None):
    happened = AT - timedelta(minutes=minutes_ago)
    monkeypatch.setattr(ctx, "now", lambda: happened)
    return ingest_ops_event(ctx, OpsEventRequest(dedup_key=key, topic=topic, text=text or key,
                                                  source="smarthome", severity="info"))


async def test_home_signals_are_compact_and_keep_transitions_despite_repeated_nudges(ctx, monkeypatch):
    path = ctx.store.path / "core.db"
    for i in range(10):
        await archive(ctx, monkeypatch, 20 - i, f"home:temp_low:{i}", text="偏冷\n" + "甲" * 500)
    await archive(ctx, monkeypatch, 100, "home:arrived:1")
    await archive(ctx, monkeypatch, 25, "home:sleep_start:1")
    await archive(ctx, monkeypatch, -1, "home:wake_up:1")
    await archive(ctx, monkeypatch, 10, "home:heartbeat:1")
    await archive(ctx, monkeypatch, 14, "mail:unread:1", topic="mail")

    events, has_new = recent_signals(path, AT - timedelta(hours=1), AT, AT - timedelta(minutes=15))
    assert has_new
    home = [event for event in events if event.get("place_key") == "ops:home"]
    assert [event["home_transition"] for event in home] == [
        "home:arrived", "home:sleep_start", "home:temp_low", "home:temp_low",
    ]
    assert [event["at"] for event in home[2:]] == [
        (AT - timedelta(minutes=12)).isoformat().replace("+00:00", "Z"),
        (AT - timedelta(minutes=11)).isoformat().replace("+00:00", "Z"),
    ]
    assert all(len(event["text"]) <= 1000 and "\n" not in event["text"] for event in home[2:])
    assert [event["text"] for event in events if event not in home] == ["mail:unread:1"]
    _, has_new = recent_signals(path, AT - timedelta(hours=1), AT, AT)
    assert not has_new


async def test_delayed_home_transition_keeps_midnight_occurrence_time(ctx, monkeypatch):
    occurred = datetime(2026, 11, 27, tzinfo=ZoneInfo("Asia/Shanghai"))
    received = occurred.replace(hour=7)
    monkeypatch.setattr(ctx, "now", lambda: received)
    receipt = await ingest_ops_event(ctx, OpsEventRequest(dedup_key="home:sleep_start:midnight", topic="home",
        text="入睡", source="smarthome", severity="info", occurred_at=occurred))
    stored = ctx.store.events.require(receipt.evt_id)
    assert (stored.occurred_at, stored.received_at) == (occurred, received)

    since = received - timedelta(hours=1)
    path = ctx.store.path / "core.db"
    assert recent_signals(path, since, received - timedelta(seconds=1), since) == ([], False)
    signals, has_new = recent_signals(path, since, received, since)
    assert has_new
    signal, = signals
    assert signal["home_transition"] == "home:sleep_start"
    assert signal["at"] == occurred.isoformat()
    assert signal["received_at"] == received.isoformat()
    assert recent_signals(path, since, received, received) == (signals, False)


async def test_home_high_temperature_is_new_signal(ctx, monkeypatch):
    await archive(ctx, monkeypatch, 5, "home:temp_high:1", text="卧室偏热")
    since = AT - timedelta(minutes=10)
    signals, has_new = recent_signals(ctx.store.path / "core.db", since, AT, since)
    assert has_new
    signal, = signals
    assert (signal["place_key"], signal["home_transition"], signal["text"]) == (
        "ops:home", "home:temp_high", "卧室偏热")


@pytest.mark.parametrize(("job", "kwargs"), [
    ("pulse", {}), ("checkpoint", {"checkpoint": True}), ("recap", {"recap": True}),
])
async def test_home_events_reach_each_plan_and_owner_state_is_persisted(ctx, tmp_path, monkeypatch, job, kwargs):
    config = PulseConfig(enabled=True, state_db_path=str(tmp_path / "pulse.db"))
    evidence = "21:52 入睡"
    await archive(ctx, monkeypatch, 70, "home:arrived:1")
    await archive(ctx, monkeypatch, 8, "home:sleep_start:1", text=evidence)
    # Recent home activity alone must be enough to run the planner when the idle guard is enabled.
    state = State(config.state_db_path)
    state.advance(job, AT - timedelta(minutes=30))
    works = SimpleNamespace(plan=lambda: (0, {key: [] for key in ("projects", "tasks", "events", "deadlines")}))
    plan = {"owner_state": {"mode": "rest", "focus": "已入睡", "evidence": [evidence]}}
    if job == "recap":
        plan["recap_summary"] = "今晚到家后，21:52 入睡。"
    model = AsyncMock(return_value=LlmResponse(json.dumps(plan, ensure_ascii=False), "test/plan", "test"))
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)))

    await run_pulse(config, {}, core_path=ctx.store.path / "core.db", at=AT, works=works, notifier=notifier,
                    model_invoke=model, **kwargs)

    system, user = model.call_args.args[2:4]
    payload = json.loads(user)
    assert payload["job_type"] == job
    assert "home:sleep_start" in system and "rest" in system and "commute" in system
    assert "home:temp_high" in system
    assert [event["home_transition"] for event in payload["events"]] == ["home:arrived", "home:sleep_start"]
    assert payload["events"][-1]["text"] == evidence
    assert state.get_owner_state()["mode"] == "rest"
    saved = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (OWNER_STATE_KEY,)).fetchone()
    assert json.loads(saved[0])["evidence"] == [evidence]
    if job == "recap":
        assert "当天有 ops:home 事件" in system
        assert plan["recap_summary"] in notifier.deliver.call_args.kwargs["plain_text"]
    else:
        notifier.deliver.assert_not_awaited()
