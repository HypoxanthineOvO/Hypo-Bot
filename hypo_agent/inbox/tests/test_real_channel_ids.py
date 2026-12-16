import pytest
from hypo_agent.schema import PlaceTarget, SendContent, SendRequest, new_id
from test_inbox import raw


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_id,seen_from", [
    ("wechat_owner", "owner"), ("wechat", "assistant"), ("qq_owner", "owner"), ("qq", "assistant"), ("tg", "assistant")])
async def test_real_channel_ids_use_config_identity_not_simulated_prefix(ctx, monkeypatch, channel_id, seen_from):
    monkeypatch.setattr(ctx.switchboard, "batch_detail", lambda batch: {"kind": "batch",
        "event_count": len(batch.event_ids), "close_reason": batch.close_reason, "rhythm": {
            "window_s": 1, "max_size": 20, "max_wait_s": 5, "cooldown_s": 10,
            "cooldown_applied": False}}, raising=False)
    original = ctx.config.current.channels.channels[0]
    channel = original.model_copy(update={"id": channel_id, "title": "真实渠道测试",
        "kind": "real", "seen_from": seen_from, "endpoint": "http://mock/" + channel_id})
    ctx.config.current.channels.channels = [channel]
    incoming = raw(ctx, channel_id + ":real-id", from_self=True)
    incoming.seen_from = seen_from
    event = (await ctx.inbox.accept(channel_id, [incoming]))[0]
    assert event.disposition == ("accepted" if seen_from == "owner" else "ignored")
    detail = next(entry.detail for entry in ctx.store.journal.list() if entry.evt_id == event.id)
    assert detail["channel"] == {"id": channel_id, "name": "真实渠道测试"}
    request = SendRequest(id=new_id("snd"), trace_id=event.bat_id, from_node="core", kind="say",
        target=PlaceTarget(place=channel_id + ":" + incoming.place.id), status="approved",
        content=[SendContent(type="text", text="测试发送")], content_hash="test-real")
    result = await ctx.outbound.send(request)
    assert result.status == ("failed" if seen_from == "owner" else "sent")
