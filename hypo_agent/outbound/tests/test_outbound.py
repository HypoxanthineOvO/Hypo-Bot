import httpx
import pytest
from hypo_agent.schema import SendRequest, PlaceTarget, SendContent, new_id


@pytest.mark.asyncio
async def test_outbound_persists_intent_before_http(ctx):
    request = SendRequest(id=new_id("snd"), trace_id="system", from_node="core",
        kind="say", target=PlaceTarget(place="sim_qq:project-group"),
        content=[SendContent(type="text", text="测试")], content_hash="test", status="approved")
    async def adapter(http_request):
        assert ctx.store.sends.require(request.id).status == "sending"
        assert ctx.store.get_send_route(request.id) == "sim_qq:project-group"
        if http_request.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        return httpx.Response(200, json={"channel_message_id": "message-one"})
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(adapter))
    result = await ctx.outbound.send(request)
    assert result.status == "sent" and result.channel_message_id == "message-one"
    assert len(ctx.store.journal.list(trace_id="system")) >= 2
    await ctx.http.aclose()
