from datetime import UTC, timedelta
import pytest
from hypo_agent.schema import Event, Place, PlaceTarget, OwnerTarget, SendRequest, SendContent, new_id
from .test_scan_limits import cap_default
from .test_rhythm import message, rhythm


def echo(ctx, key, when):
    id = new_id("evt")
    channel, place = key.split(":", 1)
    ctx.store.events.put(Event(id=id, bat_id="bat_history", dedup_key=id, kind="message",
        occurred_at=when, received_at=when, channel_id=channel, seen_from="assistant", from_self=True,
        place=Place(id=place, kind="group", title="测试场所")))


def sent(ctx, key, when, actual_route=False):
    id = new_id("snd")
    target = OwnerTarget(owner_tier="info") if actual_route else PlaceTarget(place=key)
    ctx.store.sends.put(SendRequest(id=id, trace_id="bat_history", from_node="core",
        kind="notify_owner" if actual_route else "say", target=target, status="sent",
        content=[SendContent(type="text", text="历史发言")], content_hash=id))
    if actual_route:
        ctx.store.set_send_route(id, key)
    entry = ctx.entry("bat_history", "A4", "send", "已发送历史消息", refs={"snd_id": id})
    entry.at = when
    ctx.store.journal.put(entry)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["echo", "send"])
async def test_cooldown_uses_latest_speech_beyond_default_limits(ctx, monkeypatch, source):
    key = "sim_qq:project-group"
    rhythm(ctx, window_s=5, max_wait_s=100, cooldown_s=30)
    now = ctx.now()
    for age in (120, 110):
        echo(ctx, key, now - timedelta(seconds=age))
        sent(ctx, key, now - timedelta(seconds=age - 10))
    # 真实最近一次记录放在默认上限之外，并用另一时区检验按实际时间排序。
    recent = (now - timedelta(seconds=1)).astimezone(UTC)
    if source == "echo":
        echo(ctx, key, recent)
    else:
        sent(ctx, key, recent, actual_route=True)
    sent(ctx, "sim_qq:other-group", now, actual_route=True)
    for repository in (ctx.store.events, ctx.store.sends, ctx.store.journal):
        cap_default(monkeypatch, repository)
    assert ctx.switchboard.last_spoke(key) == recent
    event = await message(ctx, f"latest-{source}")
    ctx.clock_offset_s += 6
    await ctx.switchboard.tick()
    assert ctx.store.batches.require(event.bat_id).status == "open"
    ctx.clock_offset_s += 4.1
    await ctx.switchboard.tick()
    assert ctx.store.batches.require(event.bat_id).close_reason == "window"
