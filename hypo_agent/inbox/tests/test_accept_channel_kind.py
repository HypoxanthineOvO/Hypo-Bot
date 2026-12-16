from unittest.mock import AsyncMock
import pytest
from test_inbox import raw
from test_members import joined


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_kind", ["simulated", "real"])
@pytest.mark.parametrize("member_event", [False, True])
async def test_accept_details_record_channel_kind_from_configuration(ctx, monkeypatch, channel_kind, member_event):
    channel = next(channel for channel in ctx.config.current.channels.channels if channel.id == "sim_qq")
    channel.kind = channel_kind
    monkeypatch.setattr(ctx.gate, "send_ask_notice", AsyncMock())
    incoming = joined(ctx) if member_event else raw(ctx)
    event = (await ctx.inbox.accept("sim_qq", [incoming]))[0]
    await ctx.inbox.accept("sim_qq", [incoming])
    entries = [entry for entry in ctx.store.journal.list(trace_id=event.bat_id)
               if entry.module == "A3" and entry.action == "accept"]
    assert len(entries) == 2
    assert all(entry.detail["channel_kind"] == channel_kind for entry in entries)
    assert [entry.detail["duplicate"] for entry in entries] == [False, True]
