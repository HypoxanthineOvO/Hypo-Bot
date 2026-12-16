import json
import httpx
import pytest
from hypo_agent.schema import OwnerTarget, SendDetail


@pytest.mark.asyncio
@pytest.mark.parametrize("channel_kind", ["simulated", "real"])
async def test_unknown_query_records_original_destination_and_wire_after_restart(ctx, make_send, adapter, monkeypatch, channel_kind):
    from hypo_agent.outbound import build
    request = make_send(target=OwnerTarget(owner_tier="info", topic="项目进展"))
    channel = next(c for c in ctx.config.current.channels.channels if c.id == "sim_qq")
    channel.kind = channel_kind
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda r: ["sim_qq:project-group"])
    monkeypatch.setattr(ctx.gate, "resolve_topic", lambda r, route: "original-topic")
    recovering = False
    def handle(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"supports_topics": True})
        if req.method == "POST" or not recovering:
            raise httpx.ReadTimeout("测试断线")
        return httpx.Response(200, json={"state": "sent", "channel_message_id": "already-sent"})
    adapter(handle)
    assert (await ctx.outbound.send(request)).status == "unknown"
    channel.title = "变更后的渠道名"
    channel.kind = "real" if channel_kind == "simulated" else "simulated"
    place = ctx.store.places.require("sim_qq:project-group")
    place.title = "变更后的群名"
    ctx.store.places.put(place)
    monkeypatch.setattr(ctx.gate, "resolve_topic", lambda *args: pytest.fail("查询不能重新解析话题"))
    ctx.outbound = build(ctx)
    recovering = True
    await ctx.outbound.reconcile()
    entries = [entry for entry in ctx.store.journal.list() if entry.module == "A4"]
    recorded = [SendDetail.model_validate(entry.detail) for entry in entries]
    assert all(detail.channel_kind == channel_kind for detail in recorded)
    timeout = next(item for item in recorded if item.status == "unknown" and item.phase == "result")
    assert timeout.adapter_response is None and timeout.error.code == "timeout"
    queries = [item for item in recorded if item.phase == "query_intent"]
    assert all(item.adapter_response is None for item in queries)
    result = recorded[-1]
    assert result.channel.name == "QQ·助手" and result.place.name == "GPU 项目群"
    assert result.topic == "original-topic"
    assert result.adapter_response == {"state": "sent", "channel_message_id": "already-sent",
        "confirmed": True, "note": "渠道已确认收到"}
    assert result.status == "sent" and result.attempt == 1


@pytest.mark.asyncio
async def test_preflight_failure_does_not_claim_a_send_response(ctx, make_send, adapter):
    request = make_send()
    adapter(lambda req: httpx.Response(403, json={"code": "forbidden", "message": "渠道只读", "retryable": False}))
    assert (await ctx.outbound.send(request)).status == "failed"
    entries = [entry for entry in ctx.store.journal.list() if entry.module == "A4"]
    assert all(SendDetail.model_validate(entry.detail) for entry in entries)
    assert entries[-1].detail["adapter_response"]["message"] == "渠道只读"
    assert not any(entry.detail["phase"] == "attempt" for entry in entries)
