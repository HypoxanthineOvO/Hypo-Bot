import httpx
import pytest
from hypo_agent.schema import SendDetail


@pytest.mark.asyncio
async def test_legacy_snapshot_missing_kind_stays_unknown_during_query(ctx, make_send, adapter):
    request = make_send(status="unknown", attempts=1)
    route = "sim_qq:project-group"
    snapshot = ctx.outbound.destination_snapshot(request, route)
    snapshot.pop("channel_kind", None)
    ctx.outbound.save_detail_snapshot(request, snapshot)
    ctx.store.set_send_route(request.id, route)
    ctx.store.sends.put(request)
    channel = next(channel for channel in ctx.config.current.channels.channels if channel.id == "sim_qq")
    channel.kind = "real"
    def handle(req):
        assert req.method == "GET" and req.url.path.endswith(request.id)
        return httpx.Response(200, json={"state": "sent", "channel_message_id": "legacy"})
    adapter(handle)
    await ctx.outbound.reconcile()
    recorded = [SendDetail.model_validate(entry.detail) for entry in ctx.store.journal.list()
                if entry.module == "A4"]
    assert recorded and all(detail.channel_kind is None for detail in recorded)
    assert recorded[-1].adapter_response["confirmed"] is True
