from datetime import datetime, timedelta, timezone
import json
import random
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import ValidationError

from hypo_agent.ops_notify import DeliveryResult
from hypo_agent.config.models import XRadarConfig
from hypo_agent.proactive.cli import main as proactive_cli_main, run_job
from hypo_agent.proactive.llm import LlmResponse
from hypo_agent.proactive.state import State, _utc, parse_time, stable_key
from hypo_agent.proactive.x_radar import MAX_DRIP_ATTEMPTS, drain_x_radar_queue, purge_stale_shares, run_x_radar

SHANGHAI = ZoneInfo("Asia/Shanghai")
AT = datetime(2026, 11, 24, 14, 15, tzinfo=SHANGHAI)
LAB = "wechat:lab@chatroom"
QQ = "qq:group123"


def _highlight(num: int, title: str, score: float = 0.85, *, topics=None, screenshot: bool = False):
    return {
        "url": f"https://x.com/example/status/{num}",
        "title": title,
        "content": f"{title} 详细素材摘要，包含实测参数与结论。",
        "highlight": f"{title} 背景清晰且有数据支持。",
        "score": score,
        "worthy_for_group": True,
        "wants_screenshot": screenshot,
        "topics": topics or ["AI"],
        "group_copy": {
            stable_key(LAB)[:12]: f"刚刷到 {title}，核心指标挺扎实的，丢实验室群看看。",
            stable_key(QQ)[:12]: f"刚看到 {title}，还挺有意思的。",
        },
    }


def _make_config(tmp_path, **overrides):
    params = {
        "enabled": True,
        "model": "test/radar",
        "state_db_path": str(tmp_path / "state.db"),
        "screenshot_dir": str(tmp_path / "shots"),
        "materials_jsonl_path": str(tmp_path / "materials.jsonl"),
        "max_highlights": 10,
        "drip_delivery": True,
        "drip_min_delay_minutes": 3,
        "drip_max_delay_minutes": 20,
        "drip_min_gap_minutes": 35,
        "drip_max_gap_minutes": 90,
        "drip_quiet_start_hour": 23,
        "drip_quiet_end_hour": 9,
        "drip_expire_hours": 14.0,
        "drip_max_pending_per_group": 3,
        "group_routes": [
            {"target": LAB, "topics": ["AI"], "require_group_copy": True, "include_url": True},
            {"target": QQ, "topics": ["AI"], "require_group_copy": True, "include_url": False},
        ],
    }
    params.update(overrides)
    return XRadarConfig(**params)


async def _enqueue_batch(cfg, items, *, at=AT, notifier=None, sender=None, rng=None, with_shots=False):
    collect = AsyncMock(return_value=[
        {"url": item["url"], "author": "Example", "handle": "example",
         "text": item["title"], "timestamp": at.isoformat(), "thumbnail_url": item.get("thumbnail_url"),
         "source_evt_id": item.get("source_evt_id")}
        for item in items
    ])
    model = AsyncMock(return_value=LlmResponse(json.dumps({"highlights": items}, ensure_ascii=False), "radar", "test"))

    async def screenshot_fn(_cfg, _url, out_path):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        return str(out_path)

    return await run_x_radar(
        cfg, {}, at=at, dry_run=False,
        notifier=notifier or SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)), send_photos=AsyncMock()),
        sender=sender or AsyncMock(return_value=True),
        collect=collect,
        model_invoke=model,
        screenshot_fn=screenshot_fn if with_shots else AsyncMock(return_value=None),
        rng=rng or random.Random(42),
    )


def test_drip_config_bounds_validation():
    with pytest.raises(ValidationError, match="drip_max_delay_minutes"):
        XRadarConfig(drip_min_delay_minutes=25, drip_max_delay_minutes=10)
    with pytest.raises(ValidationError, match="drip_max_gap_minutes"):
        XRadarConfig(drip_min_gap_minutes=60, drip_max_gap_minutes=30)


@pytest.mark.asyncio
async def test_drip_enqueues_immediately_without_burst_sending_groups(tmp_path):
    cfg = _make_config(tmp_path, capture_screenshots=True)
    notifier = SimpleNamespace(deliver=AsyncMock(return_value=DeliveryResult(True, True)), send_photos=AsyncMock())
    sender = AsyncMock(return_value=True)
    items = [_highlight(1, "条1", 0.95, screenshot=True), _highlight(2, "条2", 0.9), _highlight(3, "条3", 0.85)]

    await _enqueue_batch(cfg, items, at=AT, notifier=notifier, sender=sender, rng=random.Random(7), with_shots=True)

    # Telegram + machine materials happen immediately, group sender stays quiet
    assert notifier.deliver.await_count == 3
    assert sender.await_count == 0
    state = State(cfg.state_db_path)
    assert len(state.list_materials()) == 3

    for target in (LAB, QQ):
        queued = state.list_radar_share_queue(target=target, status="pending")
        assert len(queued) == 3
        due_times = [_utc(parse_time(row["due_at"])) for row in queued]
        at_utc = _utc(AT)
        assert timedelta(minutes=3) <= due_times[0] - at_utc <= timedelta(minutes=20)
        for prev, curr in zip(due_times, due_times[1:]):
            assert timedelta(minutes=35) <= curr - prev <= timedelta(minutes=90)
        assert queued[0]["image_first"] is True
        assert len(queued[0]["photos"]) == 1


@pytest.mark.asyncio
async def test_step_drain_sends_one_per_group_and_records_delivery_day(tmp_path):
    cfg = _make_config(
        tmp_path,
        capture_screenshots=True,
        drip_min_delay_minutes=5, drip_max_delay_minutes=5,
        drip_min_gap_minutes=40, drip_max_gap_minutes=40,
    )
    sender = AsyncMock(return_value=True)
    items = [_highlight(1, "条1", 0.95, screenshot=True), _highlight(2, "条2", 0.85)]
    items[0]["thumbnail_url"] = "https://cdn.example.org/cover.jpg"
    await _enqueue_batch(cfg, items, at=AT, sender=sender, with_shots=True)

    # Before due_at nothing sends
    early = await drain_x_radar_queue(cfg, sender=sender, at=AT + timedelta(minutes=4))
    assert early["sent"] == 0 and sender.await_count == 0

    # At first due_at (+5m): 1 item per target
    first = await drain_x_radar_queue(cfg, sender=sender, at=AT + timedelta(minutes=5))
    assert first["sent"] == 2
    assert sender.await_count == 2
    calls = sender.await_args_list
    assert calls[0].kwargs["image_first"] is True
    assert len(calls[0].kwargs["image_paths"]) == 1
    by_channel = {call.args[0]: call.kwargs for call in calls}
    assert by_channel["wechat"]["thumbnail_url"] == items[0]["thumbnail_url"]
    assert by_channel["wechat"]["description"] == items[0]["highlight"]
    assert "url" not in by_channel["qq"]

    # Seconds later nothing else is due
    mid = await drain_x_radar_queue(cfg, sender=sender, at=AT + timedelta(minutes=10))
    assert mid["sent"] == 0

    # After gap (+45m total): second item sends for each group
    second = await drain_x_radar_queue(cfg, sender=sender, at=AT + timedelta(minutes=45))
    assert second["sent"] == 2
    state = State(cfg.state_db_path)
    assert state.radar_group_count(LAB, "2026-11-24") == 2
    assert state.radar_group_count(QQ, "2026-11-24") == 2
    assert state.list_radar_share_queue(status="pending") == []


@pytest.mark.asyncio
async def test_post_downtime_and_cross_batch_anti_burst_respace(tmp_path):
    cfg = _make_config(
        tmp_path,
        drip_min_delay_minutes=5, drip_max_delay_minutes=5,
        drip_min_gap_minutes=45, drip_max_gap_minutes=45,
        group_routes=[{"target": LAB, "topics": ["AI"], "require_group_copy": True}],
    )
    sender = AsyncMock(return_value=True)
    await _enqueue_batch(cfg, [_highlight(1, "A", 0.9), _highlight(2, "B", 0.8), _highlight(3, "C", 0.7)],
                         at=AT, sender=sender)

    # Downtime until 4 hours later -> all 3 items are overdue
    wake = AT + timedelta(hours=4)
    res1 = await drain_x_radar_queue(cfg, sender=sender, at=wake)
    assert res1["sent"] == 1
    assert sender.await_count == 1

    # Immediate follow-up 30s later sends NOTHING because remaining items were re-spaced by 45m
    res2 = await drain_x_radar_queue(cfg, sender=sender, at=wake + timedelta(seconds=30))
    assert res2["sent"] == 0
    remaining = State(cfg.state_db_path).list_radar_share_queue(target=LAB, status="pending")
    assert len(remaining) == 2
    assert _utc(parse_time(remaining[0]["due_at"])) == _utc(wake) + timedelta(minutes=45)
    assert _utc(parse_time(remaining[1]["due_at"])) == _utc(wake) + timedelta(minutes=90)

    # Cross-batch anti-burst: new scan arriving 10m after last_sent waits remaining gap (last_sent + 45m)
    await _enqueue_batch(cfg, [_highlight(4, "D", 0.92)], at=wake + timedelta(minutes=10), sender=sender)
    all_pending = State(cfg.state_db_path).list_radar_share_queue(target=LAB, status="pending")
    assert all_pending[-1]["url"].endswith("/4")
    assert _utc(parse_time(all_pending[-1]["due_at"])) == _utc(wake) + timedelta(minutes=135)


@pytest.mark.asyncio
async def test_quiet_hours_defer_enqueue_and_block_drain(tmp_path):
    late = datetime(2026, 11, 24, 23, 15, tzinfo=SHANGHAI)
    cfg = _make_config(
        tmp_path,
        drip_min_delay_minutes=5, drip_max_delay_minutes=5,
        drip_min_gap_minutes=40, drip_max_gap_minutes=40,
        drip_quiet_start_hour=23, drip_quiet_end_hour=9, drip_expire_hours=2.0,
        group_routes=[{"target": LAB, "topics": ["AI"], "require_group_copy": True}],
    )
    sender = AsyncMock(return_value=True)
    await _enqueue_batch(cfg, [_highlight(1, "夜间1", 0.9), _highlight(2, "夜间2", 0.8)], at=late, sender=sender)

    queued = State(cfg.state_db_path).list_radar_share_queue(target=LAB, status="pending")
    expected_morning = datetime(2026, 11, 25, 9, 5, tzinfo=SHANGHAI)
    assert parse_time(queued[0]["due_at"]).astimezone(SHANGHAI) == expected_morning
    assert parse_time(queued[1]["due_at"]).astimezone(SHANGHAI) == expected_morning + timedelta(minutes=40)
    assert all(parse_time(row["expires_at"]) == late + timedelta(hours=2) for row in queued)

    quiet_res = await drain_x_radar_queue(cfg, sender=sender, at=datetime(2026, 11, 25, 2, 0, tzinfo=SHANGHAI))
    assert quiet_res["expired"] == 2
    assert quiet_res["quiet_hours"] is True and quiet_res["sent"] == 0 and sender.await_count == 0


@pytest.mark.asyncio
async def test_overflow_expires_with_active_items(tmp_path):
    cfg = _make_config(
        tmp_path,
        drip_min_delay_minutes=5, drip_max_delay_minutes=5,
        drip_min_gap_minutes=40, drip_max_gap_minutes=40,
        drip_expire_hours=3.0,
        drip_max_pending_per_group=2,
        group_routes=[{"target": LAB, "topics": ["AI"], "require_group_copy": True}],
    )
    items = [
        _highlight(1, "低分早到", 0.72),
        _highlight(2, "高分1", 0.95),
        _highlight(3, "中分", 0.85),
        _highlight(4, "高分2", 0.91),
    ]
    await _enqueue_batch(cfg, items, at=AT)

    state = State(cfg.state_db_path)
    pending = state.list_radar_share_queue(target=LAB, status="pending")
    queued = state.list_radar_share_queue(target=LAB, status="queued")
    assert len(pending) == 2
    assert {row["url"].rsplit("/", 1)[-1] for row in queued} == {"1", "3"}
    # The two highest scores get the first delivery slots.
    assert {row["url"].rsplit("/", 1)[-1] for row in pending} == {"2", "4"}
    assert [_utc(parse_time(row["due_at"])) for row in pending] == [
        _utc(AT + timedelta(minutes=5)),
        _utc(AT + timedelta(minutes=45)),
    ]

    # Overflow shares the same hard deadline.
    res = await drain_x_radar_queue(cfg, sender=AsyncMock(return_value=True), at=AT + timedelta(hours=4))
    assert res["expired"] == 4 and res["sent"] == 0
    assert not state.list_radar_share_queue(target=LAB, status="pending")
    assert not state.list_radar_share_queue(target=LAB, status="queued")


@pytest.mark.asyncio
@pytest.mark.parametrize("hours", [3.0, 24.0])
async def test_daily_cap_defers_and_disabled_route_cancels_pending(tmp_path, hours):
    cfg = _make_config(
        tmp_path,
        drip_min_delay_minutes=5, drip_max_delay_minutes=5,
        drip_min_gap_minutes=30, drip_max_gap_minutes=30,
        drip_quiet_start_hour=23, drip_quiet_end_hour=9,
        drip_expire_hours=hours,
        group_routes=[
            {"target": LAB, "topics": ["AI"], "require_group_copy": True, "daily_cap": 1},
            {"target": QQ, "topics": ["AI"], "require_group_copy": True},
        ],
    )
    sender = AsyncMock(return_value=True)
    await _enqueue_batch(cfg, [_highlight(1, "今天1", 0.95), _highlight(2, "超日限2", 0.85)], at=AT, sender=sender)

    # First drain sends item 1 for LAB and QQ
    res1 = await drain_x_radar_queue(cfg, sender=sender, at=AT + timedelta(minutes=5))
    assert res1["sent"] == 2

    # Second drain hits LAB daily_cap=1 -> defers LAB's item 2 to tomorrow 09:05, while QQ sends item 2!
    res2 = await drain_x_radar_queue(cfg, sender=sender, at=AT + timedelta(minutes=35))
    assert res2["sent"] == 1 and res2["deferred"] == 1
    lab_pending = State(cfg.state_db_path).list_radar_share_queue(target=LAB, status="pending")
    assert len(lab_pending) == 1
    assert parse_time(lab_pending[0]["due_at"]).astimezone(SHANGHAI) == datetime(2026, 11, 25, 9, 5, tzinfo=SHANGHAI)
    assert parse_time(lab_pending[0]["expires_at"]) == AT + timedelta(hours=hours)

    # Disabling LAB route cancels pending shares for LAB on next drain
    cfg_disabled = cfg.model_copy(update={
        "group_routes": [cfg.group_routes[0].model_copy(update={"enabled": False}), cfg.group_routes[1]]
    })
    res3 = await drain_x_radar_queue(cfg_disabled, sender=sender, at=datetime(2026, 11, 25, 9, 10, tzinfo=SHANGHAI))
    if hours == 3:
        assert res3["expired"] == 1 and res3["sent"] == 0
        return
    assert res3["cancelled"] == 1 and res3["sent"] == 0
    assert State(cfg.state_db_path).list_radar_share_queue(target=LAB, status="cancelled") != []


@pytest.mark.asyncio
async def test_failure_isolation_and_backoff_until_max_attempts(tmp_path):
    cfg = _make_config(
        tmp_path,
        drip_min_delay_minutes=5, drip_max_delay_minutes=5,
        drip_expire_hours=10.0,
        drip_quiet_start_hour=None, drip_quiet_end_hour=None,
    )

    async def flaky_sender(channel, place, text, key, **_kwargs):
        if channel == "wechat":
            raise httpx.ConnectError("gateway down")
        return True

    await _enqueue_batch(cfg, [_highlight(1, "条1", 0.9)], at=AT)

    # Attempt 1 fails for LAB (deferred +15m) while QQ succeeds immediately!
    t1 = AT + timedelta(minutes=5)
    res1 = await drain_x_radar_queue(cfg, sender=flaky_sender, at=t1)
    assert res1["sent"] == 1 and res1["deferred"] == 1 and res1["failed"] == 0
    lab_row = State(cfg.state_db_path).list_radar_share_queue(target=LAB, status="pending")[0]
    assert lab_row["attempts"] == 1
    assert _utc(parse_time(lab_row["due_at"])) == _utc(t1 + timedelta(minutes=15))

    # Attempt 2 (+15m) fails -> deferred +30m
    t2 = t1 + timedelta(minutes=15)
    res2 = await drain_x_radar_queue(cfg, sender=flaky_sender, at=t2)
    assert res2["deferred"] == 1
    lab_row = State(cfg.state_db_path).list_radar_share_queue(target=LAB, status="pending")[0]
    assert lab_row["attempts"] == 2
    assert _utc(parse_time(lab_row["due_at"])) == _utc(t2 + timedelta(minutes=30))

    # Attempt 3 hits MAX_DRIP_ATTEMPTS -> marked 'failed'
    assert MAX_DRIP_ATTEMPTS == 3
    t3 = t2 + timedelta(minutes=30)
    res3 = await drain_x_radar_queue(cfg, sender=flaky_sender, at=t3)
    assert res3["failed"] == 1
    failed_rows = State(cfg.state_db_path).list_radar_share_queue(target=LAB, status="failed")
    assert len(failed_rows) == 1 and failed_rows[0]["attempts"] == 3


@pytest.mark.asyncio
async def test_dry_run_preview_has_planned_due_at_and_creates_no_db(tmp_path, offline_thumbnails):
    cfg = _make_config(
        tmp_path,
        drip_min_delay_minutes=5, drip_max_delay_minutes=5,
        drip_min_gap_minutes=40, drip_max_gap_minutes=40,
        group_routes=[{"target": LAB, "topics": ["AI"], "require_group_copy": True}],
    )
    items = [_highlight(1, "干跑1", 0.9), _highlight(2, "干跑2", 0.8)]
    collect = AsyncMock(return_value=[
        {"url": item["url"], "author": "Example", "handle": "example",
         "text": item["title"], "timestamp": AT.isoformat()}
        for item in items
    ])
    model = AsyncMock(return_value=LlmResponse(json.dumps({"highlights": items}, ensure_ascii=False), "radar", "test"))

    dry = await run_x_radar(cfg, {}, dry_run=True, collect=collect, model_invoke=model, at=AT, rng=random.Random(1))
    assert not State(cfg.state_db_path).path.exists()
    preview_lab = dry["preview"]["groups"][LAB]
    assert len(preview_lab) == 2
    assert preview_lab[0]["planned_due_at"] == (AT + timedelta(minutes=5)).isoformat()
    assert preview_lab[1]["planned_due_at"] == (AT + timedelta(minutes=45)).isoformat()

    drain_dry = await drain_x_radar_queue(cfg, dry_run=True, at=AT)
    offline_thumbnails.assert_not_awaited()
    assert drain_dry["dry_run"] is True and drain_dry["pending"] == 0
    assert not State(cfg.state_db_path).path.exists()


@pytest.mark.asyncio
async def test_duty_run_once_drains_due_drip_shares_and_cli_drain_only(ctx, tmp_path, monkeypatch):
    cfg = _make_config(
        tmp_path,
        drip_min_delay_minutes=5, drip_max_delay_minutes=5,
        drip_min_gap_minutes=40, drip_max_gap_minutes=40,
        group_routes=[{"target": "console:owner", "topics": ["AI"], "require_group_copy": False}],
    )
    now_ref = [AT]
    monkeypatch.setattr(ctx, "now", lambda: now_ref[0])
    ctx.config.current.schedule.items = []
    ctx.config.current.proactive.pulse.enabled = False
    ctx.config.current.proactive.idle_scheduler.enabled = False
    ctx.config.current.proactive.family_care.enabled = False
    ctx.config.current.proactive.x_radar = cfg

    # Enqueue 1 due share via run_x_radar without Duty running yet
    item = {
        "url": "https://x.com/example/status/99",
        "title": "值班队列测试",
        "content": "详细内容",
        "highlight": "值班定时投递验证",
        "score": 0.9,
        "worthy_for_group": True,
        "topics": ["AI"],
    }
    await _enqueue_batch(cfg, [item], at=AT)

    # Not yet due at +2m -> Duty sends nothing, emits zero timer events
    now_ref[0] = AT + timedelta(minutes=2)
    await ctx.duty.run_once()
    assert ctx.store.events.list(kind="timer") == []
    assert State(cfg.state_db_path).list_radar_share_queue(status="pending") != []

    # At +5m -> Duty drains via core_sender cleanly without timer events
    now_ref[0] = AT + timedelta(minutes=5)
    await ctx.duty.run_once()
    assert ctx.store.events.list(kind="timer") == []
    assert State(cfg.state_db_path).list_radar_share_queue(status="pending") == []
    assert State(cfg.state_db_path).list_radar_share_queue(status="sent") != []
    expected_snd = "snd_proactive_" + stable_key([
        State(cfg.state_db_path).list_radar_share_queue(status="sent")[0]["batch_id"],
        "console:owner",
        item["url"],
    ])
    assert ctx.store.sends.require(expected_snd).target.place == "console:owner"

    # CLI run_job and --drain-only wiring sanity
    snapshot = SimpleNamespace(proactive=SimpleNamespace(x_radar=cfg, llm_providers={}))
    dry_res = await run_job("x_radar_drip", snapshot, tmp_path, dry_run=True, at=now_ref[0])
    assert dry_res["dry_run"] is True and dry_res["pending"] == 0
    assert callable(proactive_cli_main)


async def test_image_type_error_is_not_retried_as_text(tmp_path):
    cfg = _make_config(tmp_path, capture_screenshots=True, drip_min_delay_minutes=5, drip_max_delay_minutes=5)
    await _enqueue_batch(cfg, [_highlight(1, "图片", 0.95, screenshot=True)], with_shots=True)
    sender = AsyncMock(side_effect=TypeError("image processing"))
    with pytest.raises(TypeError, match="image processing"):
        await drain_x_radar_queue(cfg, sender=sender, at=AT + timedelta(minutes=5))
    sender.assert_awaited_once()
    assert sender.await_args.kwargs["image_paths"] and sender.await_args.kwargs["image_first"]


async def test_purge_legacy_backlog_uses_original_material_time(tmp_path):
    cfg = _make_config(tmp_path, drip_max_pending_per_group=1)
    state = State(cfg.state_db_path)
    old = AT - timedelta(days=6)
    await _enqueue_batch(cfg, [_highlight(1, "旧稿", .95), _highlight(2, "积压", .91)], at=old)
    with state.open() as db:
        db.execute("UPDATE x_radar_share_queue SET created_at=?, expires_at=?, due_at=?",
                   tuple(_utc(t).isoformat() for t in (AT, AT + timedelta(days=2), AT)))
    preview = await drain_x_radar_queue(cfg, dry_run=True, at=AT)
    assert preview["would_expire"] == 4 and not preview["would_send"]
    assert purge_stale_shares(cfg, at=AT) == 4
    assert purge_stale_shares(cfg, at=AT) == 0
    assert len(state.list_radar_share_queue(status="expired")) == 4
    await _enqueue_batch(cfg, [_highlight(3, "新稿", .96)], at=AT)
    assert len(state.list_radar_share_queue()) == 2


def test_purge_cli_preview_and_cleanup_without_delivery(tmp_path, monkeypatch, capsys):
    from hypo_agent.config.loader import load
    from hypo_agent.proactive import cli

    snapshot = load("config")
    snapshot.gate.dry_run = False
    cfg = snapshot.proactive.x_radar = _make_config(tmp_path)
    state = State(cfg.state_db_path)
    old = AT - timedelta(days=6)
    state.enqueue_radar_shares(LAB, [dict(
        id="old", batch_id="legacy", url="https://example.test/old", text="旧稿",
        due_at=AT, created_at=old, expires_at=AT + timedelta(days=1),
    )], max_pending=1, at=old)
    monkeypatch.setattr(cli, "load", lambda directory: snapshot)
    monkeypatch.setattr(cli, "utc_now", lambda: AT)
    args = ["x-radar", "--purge-stale-shares"]
    assert proactive_cli_main([*args, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out) == {"would_expire": 1}
    assert len(state.list_radar_share_queue()) == 1
    assert proactive_cli_main(args) == 0
    assert json.loads(capsys.readouterr().out) == {"expired": 1}
    assert len(state.list_radar_share_queue(status="expired")) == 1


async def test_queue_preview_handles_rows_cancelled_between_reads(tmp_path, monkeypatch):
    cfg = _make_config(tmp_path)
    await _enqueue_batch(cfg, [_highlight(1, "过期候选", .95)], at=AT)
    original = State.radar_deadlines

    def concurrent_cancel(state, hours):
        assert state.cancel_pending_radar_shares(LAB) == 1
        return original(state, hours)

    monkeypatch.setattr(State, "radar_deadlines", concurrent_cancel)
    preview = await drain_x_radar_queue(cfg, dry_run=True, at=AT + timedelta(hours=15))
    assert preview["would_expire"] == 2 and preview["pending"] == 0 and not preview["would_send"]


async def test_thumbnail_lookup_only_after_routing(tmp_path, offline_thumbnails):
    cfg = _make_config(tmp_path, group_routes=[
        {"target": target, "topics": ["AI"], "include_url": True} for target in (LAB, QQ)
    ])
    items = [_highlight(1, "有图"), _highlight(2, "无图"), _highlight(3, "未入选", topics=["音乐"])]
    items[0]["thumbnail_url"] = "//cdn.example/a.jpg#crop"
    items[1]["thumbnail_url"] = "http://localhost/unsafe"
    offline_thumbnails.return_value = "https://cdn.example/b.jpg#crop"
    await _enqueue_batch(cfg, items)
    offline_thumbnails.assert_awaited_once_with(items[1]["url"])
    state = State(cfg.state_db_path)
    cards = [json.loads(row[0]) for row in state.read("SELECT payload FROM x_radar_share_cards")]
    assert sorted(c.get("thumbnail_url", "") for c in cards) == [
        "", "https://cdn.example/a.jpg", "https://cdn.example/a.jpg", "https://cdn.example/b.jpg",
    ]

    with state.open() as db:
        db.execute("UPDATE x_radar_share_cards SET payload=json_set(payload,'$.thumbnail_url','http://127.1/o')")
    sender = AsyncMock(return_value=True)
    await drain_x_radar_queue(cfg, sender=sender, at=AT + timedelta(minutes=25))
    assert sender.await_count == 2
    assert all("thumbnail_url" not in call.kwargs and call.kwargs["url"] for call in sender.await_args_list)


@pytest.mark.parametrize("target, source_evt_id", [(QQ, None), (LAB, "evt_original")])
@pytest.mark.parametrize("drip", [True, False])
async def test_skip_thumbnail_for_text_or_forward(tmp_path, offline_thumbnails, target, source_evt_id, drip):
    cfg = _make_config(tmp_path, drip_delivery=drip, group_routes=[
        {"target": target, "topics": ["AI"], "include_url": True},
    ])
    item = _highlight(1, "无图")
    item["source_evt_id"] = source_evt_id
    sender = AsyncMock(return_value=True)
    await _enqueue_batch(cfg, [item], sender=sender)
    if drip:
        await drain_x_radar_queue(cfg, sender=sender, at=AT + timedelta(minutes=25))
    sender.assert_awaited_once()
    assert sender.await_args.kwargs["url"] == item["url"]
    assert sender.await_args.kwargs.get("source_evt_id") == source_evt_id
    offline_thumbnails.assert_not_awaited()
