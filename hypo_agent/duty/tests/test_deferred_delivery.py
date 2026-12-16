import asyncio
from contextlib import closing
from datetime import timedelta
import json
import sqlite3
from unittest.mock import AsyncMock

import pytest

from hypo_agent.duty.deferred import (PREFIX, cancel_deferred_delivery, flush_deferred_deliveries,
                                      list_deferred_deliveries, main, schedule_deferred_delivery)
from hypo_agent.schema import Event, OwnerTarget, Place, PlaceTarget, new_id


def archive(ctx, at, *, transition=None, passive=False):
    event = Event(id=new_id("evt"), kind="message", bat_id=new_id("bat"),
                  dedup_key=f"ops:home:{transition}:{new_id('evt')}" if transition else new_id("evt"),
                  occurred_at=at, received_at=at, channel_id="ops" if transition else "qq_owner",
                  place=Place(id="home", kind="direct", title="家居") if transition else None,
                  seen_from=None if transition else "owner", from_self=None if transition else True,
                  passive_system=passive)
    ctx.store.events.put(event)


async def test_timed_delivery_flows_through_duty_and_real_gate(ctx, monkeypatch, adapter_mock):
    start = now = ctx.now()
    monkeypatch.setattr(ctx, "now", lambda: now)
    db = ctx.store.db
    target = OwnerTarget(owner_tier="info")
    item = schedule_deferred_delivery(db, "daily", target=target, text="早上好",
                                      deliver_at=(start + timedelta(minutes=1)).isoformat(), now=start)
    assert schedule_deferred_delivery(db, "daily", target=target, text="早上好",
                                      deliver_at=start + timedelta(minutes=1)) == item
    with pytest.raises(ValueError, match="already in use"):
        schedule_deferred_delivery(db, "daily", target=target, text="修改内容", deliver_at=start)
    await ctx.duty.run_once()
    assert not adapter_mock.sent
    now += timedelta(minutes=1)
    await ctx.duty.run_once()
    await ctx.duty.run_once()
    assert len(adapter_mock.sent) == 1
    (stored,) = list_deferred_deliveries(db)
    assert stored.gate_status == stored.status == "sent"
    assert ctx.store.sends.require(item.request_id).target == target
    assert not cancel_deferred_delivery(db, item.id)


@pytest.mark.parametrize("trigger", ["wake_event", "owner_activity", "fallback"])
async def test_wake_delivery_ignores_early_and_passive_signals(ctx, monkeypatch, trigger):
    start = ctx.now()
    not_before = start + timedelta(hours=2)
    fallback_at = not_before + timedelta(hours=1)
    target = PlaceTarget(place="sim_wechat:some_group")
    item = schedule_deferred_delivery(ctx.store.db, "wake", target=target, text="早上发到群里",
                                      not_before=not_before, fallback_at=fallback_at, now=start)
    submit = AsyncMock(side_effect=lambda request: request.model_copy(update={"status": "sent"}))
    monkeypatch.setattr(ctx.gate, "submit", submit)
    archive(ctx, start + timedelta(minutes=1), transition="wake_up")
    archive(ctx, not_before + timedelta(seconds=1), passive=True)
    await flush_deferred_deliveries(ctx, not_before + timedelta(seconds=2))
    submit.assert_not_awaited()
    activity_at = not_before + timedelta(minutes=1)
    if trigger == "wake_event":
        archive(ctx, activity_at, transition="wake_up")
    elif trigger == "owner_activity":
        archive(ctx, activity_at)
    else:
        activity_at = fallback_at
    (finished,) = await flush_deferred_deliveries(ctx, activity_at)
    assert (finished.status, finished.request_id) == ("sent", item.request_id)
    await flush_deferred_deliveries(ctx, fallback_at + timedelta(minutes=1))
    submit.assert_awaited_once()
    request = submit.await_args.args[0]
    assert request.kind == "say" and request.target == target


async def test_interrupted_claim_uses_persisted_gate_result_or_fails_without_resending(ctx, monkeypatch):
    now = ctx.now()
    target = OwnerTarget(owner_tier="info")
    good = schedule_deferred_delivery(ctx.store.db, "confirmed", target=target, text="已发出",
                                      deliver_at=now, now=now)
    missing = schedule_deferred_delivery(ctx.store.db, "uncertain", target=target, text="等待确认",
                                         deliver_at=now, now=now)
    for item in (good, missing):
        ctx.store.db.execute("UPDATE meta SET value=json_set(value, '$.status', 'dispatching') WHERE key=?",
                             (PREFIX + item.id,))
    req = ctx.gate.owner_request("info", good.text, request_id=good.request_id)
    ctx.store.sends.put(req.model_copy(update={"status": "sent"}))
    submit = AsyncMock()
    monkeypatch.setattr(ctx.gate, "submit", submit)
    await flush_deferred_deliveries(ctx, now)
    await flush_deferred_deliveries(ctx, now)
    submit.assert_not_awaited()
    confirmed, uncertain = list_deferred_deliveries(ctx.store.db)
    assert confirmed.status == "sent"
    assert uncertain.status == "failed" and uncertain.error == "interrupted_before_gate"


@pytest.mark.parametrize(("initial_status", "final_status", "delivery_status"), [
    ("unknown", "sent", "sent"),
    ("received", "dry_run", "sent"),
    ("unknown", "blocked", "failed"),
])
async def test_awaiting_gate_result_is_polled_without_resubmitting(
    ctx, monkeypatch, initial_status, final_status, delivery_status,
):
    now = ctx.now()
    db = ctx.store.db
    item = schedule_deferred_delivery(db, "poll", target=OwnerTarget(owner_tier="info"),
                                      text="等待渠道回执", deliver_at=now, now=now)
    request = ctx.gate.owner_request("info", item.text, request_id=item.request_id)
    awaiting = request.model_copy(update={"status": initial_status})
    submit = AsyncMock(return_value=awaiting)
    monkeypatch.setattr(ctx.gate, "submit", submit)

    assert await flush_deferred_deliveries(ctx, now) == []
    (stored,) = list_deferred_deliveries(db)
    assert (stored.status, stored.gate_status, stored.error) == ("dispatching", initial_status, None)

    assert await flush_deferred_deliveries(ctx, now + timedelta(minutes=1)) == []
    ctx.store.sends.put(awaiting)
    assert await flush_deferred_deliveries(ctx, now + timedelta(minutes=2)) == []
    ctx.store.sends.put(request.model_copy(update={"status": final_status}))
    (finished,) = await flush_deferred_deliveries(ctx, now + timedelta(minutes=3))
    assert (finished.status, finished.gate_status) == (delivery_status, final_status)
    assert finished.error == (None if delivery_status == "sent" else final_status)
    assert list_deferred_deliveries(db) == [finished]
    assert await flush_deferred_deliveries(ctx, now + timedelta(minutes=4)) == []
    submit.assert_awaited_once()


async def test_concurrent_flush_claims_once_and_preserves_failure(ctx, monkeypatch):
    now = ctx.now()
    item = schedule_deferred_delivery(ctx.store.db, "retry", target=OwnerTarget(owner_tier="info"),
                                      text="一次投递", deliver_at=now)
    entered, release = asyncio.Event(), asyncio.Event()

    async def submit(request):
        entered.set()
        await release.wait()
        raise RuntimeError("simulated transport failure")

    mocked_submit = AsyncMock(side_effect=submit)
    monkeypatch.setattr(ctx.gate, "submit", mocked_submit)
    running = asyncio.create_task(flush_deferred_deliveries(ctx, now))
    await entered.wait()
    assert await flush_deferred_deliveries(ctx, now) == []
    assert not cancel_deferred_delivery(ctx.store.db, item.id)
    release.set()
    (finished,) = await running
    assert finished.status == "failed" and finished.error == "RuntimeError"
    assert await flush_deferred_deliveries(ctx, now) == []
    mocked_submit.assert_awaited_once()


def test_cli_schedules_lists_and_cancels_using_a_separate_connection(ctx, capsys):
    path = ctx.store.path / "core.db"
    prefix = ["--db", str(path)]
    assert main([*prefix, "schedule", "worker", "--text", "提醒", "--owner-tier", "info",
                 "--on-wake", "--not-before", "2026-11-28T07:00:00+08:00"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "pending"
    with closing(sqlite3.connect(path, isolation_level=None)) as other:
        item, = list_deferred_deliveries(other)
        assert item.id == "worker" and item.trigger == "on_wake"
    assert main([*prefix, "cancel", "worker"]) == 0
    assert main([*prefix, "list"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "cancelled"
