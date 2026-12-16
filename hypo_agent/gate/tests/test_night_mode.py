from contextlib import closing
from datetime import datetime, timedelta, timezone
import sqlite3
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hypo_agent.config.models import NightAutonomousConfig
from hypo_agent.gate.night_mode import evaluate_night_autonomous, is_in_night_window, owner_recently_active
from hypo_agent.runtime.context_inject import delivery_facts, load_snapshot, prepare_context, with_delivery_facts
from hypo_agent.schema import Delivery, Event, new_id


LOCAL_TZ = ZoneInfo("Asia/Shanghai")


def local_time(hour, minute=0):
    return datetime(2026, 12, 4, hour, minute, tzinfo=LOCAL_TZ)


def archive_message(ctx, at, *, dedup_key=None, **fields):
    event_id = new_id("evt")
    event = Event(id=event_id, bat_id=new_id("bat"), kind="message", dedup_key=dedup_key or event_id,
                  occurred_at=at, received_at=at, **fields)
    return ctx.store.events.put(event)


def test_default_is_disabled(ctx):
    assert evaluate_night_autonomous(ctx, local_time(1)) == {
        "enabled": False,
        "active": False,
        "reason": "disabled",
        "owner_sleeping": False,
        "in_night_window": False,
        "auto_approve_known_reversible": True,
        "suppress_non_urgent_owner_interrupts": True,
        "guidance": "",
    }


@pytest.mark.parametrize("hour,minute,expected", [
    (23, 29, False), (23, 30, True), (23, 45, True), (1, 0, True),
    (7, 59, True), (8, 0, False), (15, 0, False),
])
def test_window_crosses_midnight(hour, minute, expected):
    utc = local_time(hour, minute).astimezone(timezone.utc)
    assert is_in_night_window(NightAutonomousConfig(), utc, LOCAL_TZ) is expected


@pytest.mark.parametrize("hour,minute,expected", [
    (0, 59, False), (1, 0, True), (6, 59, True), (7, 0, False), (23, 45, False),
])
def test_window_on_same_day(hour, minute, expected):
    cfg = NightAutonomousConfig(start_hour=1, start_minute=0, end_hour=7)
    assert is_in_night_window(cfg, local_time(hour, minute), LOCAL_TZ) is expected


def test_equal_window_boundaries_are_empty():
    cfg = NightAutonomousConfig(start_hour=8, start_minute=0, end_hour=8)
    assert not any(is_in_night_window(cfg, local_time(hour), LOCAL_TZ) for hour in range(24))


def test_sleep_takes_precedence_over_schedule_and_recent_activity(ctx):
    now = local_time(15)
    cfg = ctx.config.current.gate.night_autonomous
    cfg.enabled = True
    home = {"channel_id": "ops", "place": {"id": "home", "kind": "direct", "title": "家居"}}
    archive_message(ctx, now - timedelta(hours=1), dedup_key="ops:home:sleep_start:test", **home)
    archive_message(ctx, now - timedelta(minutes=5), channel_id="sim_wechat_owner", seen_from="owner", from_self=True)
    assert owner_recently_active(ctx, now, 15)

    status = evaluate_night_autonomous(ctx, now)
    assert status["active"] and status["owner_sleeping"]
    assert status["reason"] == "owner_sleeping"
    assert not status["in_night_window"]
    assert 0 < len(status["guidance"]) <= 220

    cfg.respect_sleep_state = False
    status = evaluate_night_autonomous(ctx, now)
    assert status["reason"] == "daytime" and not status["owner_sleeping"]

    cfg.respect_sleep_state = True
    archive_message(ctx, now, dedup_key="ops:home:wake_up:test", **home)
    assert evaluate_night_autonomous(ctx, now)["reason"] == "daytime"


def test_recent_owner_activity_suppresses_scheduled_night_mode(ctx):
    now = local_time(1)
    cfg = ctx.config.current.gate.night_autonomous
    cfg.enabled = True
    archive_message(ctx, now - timedelta(minutes=15), channel_id="sim_wechat_owner", seen_from="owner", from_self=True)
    archive_message(ctx, now - timedelta(minutes=1), channel_id="sim_wechat", seen_from="assistant", from_self=True)
    assert not owner_recently_active(ctx, now, 15)
    assert evaluate_night_autonomous(ctx, now)["reason"] == "night_window"

    archive_message(ctx, now - timedelta(minutes=14), channel_id="sim_wechat_owner", seen_from="owner", from_self=True)
    assert owner_recently_active(ctx, now, 15)
    status = evaluate_night_autonomous(ctx, now)
    assert not status["active"] and status["in_night_window"]
    assert status["reason"] == "owner_active" and status["guidance"] == ""

    cfg.active_owner_grace_minutes = 0
    assert evaluate_night_autonomous(ctx, now)["reason"] == "night_window"


def test_recent_owner_activity_across_dst_fall_back(ctx, monkeypatch):
    tz = ZoneInfo("America/New_York")
    now = datetime(2026, 11, 1, 1, 10, tzinfo=tz, fold=1)
    monkeypatch.setattr(ctx, "timezone", lambda: tz)
    ctx.config.current.gate.night_autonomous.enabled = True
    owner = {"channel_id": "sim_wechat_owner", "seen_from": "owner", "from_self": True}
    archive_message(ctx, now.replace(minute=40, fold=0), **owner)  # 30 分钟前
    assert evaluate_night_autonomous(ctx, now)["reason"] == "night_window"

    archive_message(ctx, now.replace(minute=55, fold=0), **owner)  # 恰好 15 分钟前
    assert not owner_recently_active(ctx, now, 15)
    archive_message(ctx, now.replace(minute=58, fold=0), **owner)  # 12 分钟前
    assert evaluate_night_autonomous(ctx, now)["reason"] == "owner_active"


def test_no_activity_with_missing_or_empty_database(ctx):
    night = local_time(1)
    ctx.config.current.gate.night_autonomous.enabled = True
    assert not owner_recently_active(ctx, night, 15)
    assert not owner_recently_active(SimpleNamespace(), night, 15)
    with closing(sqlite3.connect(":memory:")) as db:
        empty = SimpleNamespace(config=ctx.config, timezone=ctx.timezone, store=SimpleNamespace(db=db))
        assert not owner_recently_active(empty, night, 15)
        assert evaluate_night_autonomous(empty, night)["reason"] == "night_window"


def test_disabled_policy_flags_are_reflected_in_guidance(ctx):
    cfg = ctx.config.current.gate.night_autonomous
    cfg.enabled = True
    cfg.auto_approve_known_reversible = False
    cfg.suppress_non_urgent_owner_interrupts = False
    status = evaluate_night_autonomous(ctx, local_time(1))
    assert status["active"]
    assert not status["auto_approve_known_reversible"] and not status["suppress_non_urgent_owner_interrupts"]
    assert "常规授权" in status["guidance"]
    assert "notify_owner(important)" not in status["guidance"]


@pytest.mark.parametrize("kind", ["director", "manager", "chat"])
def test_delivery_facts_injects_only_for_director_and_manager(ctx, active_delivery, monkeypatch, kind):
    node, delivery = active_delivery
    node = node.model_copy(update={"kind": kind})
    ctx.config.current.gate.night_autonomous.enabled = True
    monkeypatch.setattr(ctx, "now", lambda: local_time(1))
    facts = delivery_facts(ctx, node, delivery)
    outgoing = with_delivery_facts(ctx, node, delivery)
    sent = Delivery.model_validate_json(outgoing.model_dump_json()).facts or {}
    assert ctx.gate.night_autonomous() == evaluate_night_autonomous(ctx)
    if kind == "chat":
        assert "night_autonomous" not in facts and "night_autonomous" not in sent
    else:
        assert facts["night_autonomous"]["reason"] == "night_window"
        assert sent["night_autonomous"] == facts["night_autonomous"]


def test_retry_refreshes_night_mode_from_persisted_snapshot(ctx, active_delivery, monkeypatch):
    node, delivery = active_delivery
    ctx.config.current.gate.night_autonomous.enabled = True
    now = local_time(7, 59)
    monkeypatch.setattr(ctx, "now", lambda: now)
    delivery.facts = {"original": "随派送保留"}
    prepare_context(ctx, node, delivery, "test-session")
    snapshot = load_snapshot(ctx.store, delivery.id)["delivery_facts"]["night_autonomous"]
    outgoing = with_delivery_facts(ctx, node, delivery)
    assert outgoing.facts["night_autonomous"] == snapshot

    now = local_time(8)
    assert "night_autonomous" not in delivery_facts(ctx, node, delivery)
    retried = with_delivery_facts(ctx, node, outgoing)
    assert retried.facts["original"] == "随派送保留"
    assert "night_autonomous" not in retried.facts
    assert load_snapshot(ctx.store, delivery.id)["delivery_facts"]["night_autonomous"] == snapshot

    archive_message(ctx, now, channel_id="ops", payload={"home_transition": "home:sleep_start"},
                    place={"id": "home", "kind": "direct", "title": "家居"})
    assert with_delivery_facts(ctx, node, delivery).facts["night_autonomous"]["reason"] == "owner_sleeping"


def test_context_now_preserves_dst_fold_for_night_grace(ctx, monkeypatch):
    ny = ZoneInfo("America/New_York")
    ctx.config.current.runtime.timezone = "America/New_York"
    ctx.config.current.gate.night_autonomous.enabled = True
    ctx.config.current.gate.night_autonomous.active_owner_grace_minutes = 15
    first_0115 = datetime(2026, 11, 1, 1, 15, tzinfo=ny, fold=0)
    second_0120 = datetime(2026, 11, 1, 1, 20, tzinfo=ny, fold=1)
    archive_message(ctx, first_0115, channel_id="sim_wechat", from_self=True, seen_from="owner")
    monkeypatch.setattr("hypo_agent.core.context.now", lambda _tz: second_0120)
    ctx.clock_offset_s = 0
    assert ctx.now().fold == 1
    assert evaluate_night_autonomous(ctx)["reason"] == "night_window"
