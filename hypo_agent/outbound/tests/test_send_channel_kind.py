import httpx
import pytest
from hypo_agent.schema import SendDetail


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_kind", ["simulated", "real"])
async def test_every_send_stage_records_configured_channel_kind_and_readable_receipt(
        ctx, make_send, adapter, channel_kind):
    channel = next(channel for channel in ctx.config.current.channels.channels if channel.id == "sim_qq")
    channel.kind = channel_kind
    request = make_send()
    def handle(req):
        if req.method == "GET":
            return httpx.Response(200, json={"can_send": True})
        return httpx.Response(200, json={"channel_message_id": "opaque-id"})
    adapter(handle)
    assert (await ctx.outbound.send(request)).status == "sent"
    recorded = [SendDetail.model_validate(entry.detail) for entry in ctx.store.journal.list()
                if entry.module == "A4" and entry.refs.snd_id == request.id]
    assert [detail.phase for detail in recorded] == ["intent", "attempt", "result"]
    assert all(detail.channel_kind == channel_kind for detail in recorded)
    assert recorded[0].adapter_response is None
    assert recorded[-1].adapter_response == {"channel_message_id": "opaque-id",
        "confirmed": True, "note": "渠道已确认收到"}


@pytest.mark.asyncio
async def test_not_seen_query_has_readable_unconfirmed_result(ctx, make_send, adapter):
    request = make_send()
    posts = []
    def handle(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        if req.method == "POST":
            posts.append(req)
            if len(posts) == 1:
                raise httpx.ReadTimeout("回执丢失")
            return httpx.Response(200, json={"channel_message_id": "one"})
        return httpx.Response(200, json={"state": "not_seen"})
    adapter(handle)
    assert (await ctx.outbound.send(request)).status == "sent"
    detail = next(SendDetail.model_validate(entry.detail) for entry in ctx.store.journal.list()
                  if entry.module == "A4" and entry.detail["phase"] == "query_result")
    assert detail.adapter_response == {"state": "not_seen", "confirmed": False,
                                       "note": "渠道未见过这条发送申请"}
    assert detail.error is None
