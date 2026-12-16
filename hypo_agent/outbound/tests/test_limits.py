import json

import httpx
import pytest
from hypo_agent.schema import SendContent


@pytest.mark.asyncio
@pytest.mark.parametrize("caps,content", [
    ({"read_only": True}, None),
    ({"can_send": False}, None),
    ({"can_send_file": False}, [SendContent(type="file", file_id="fil_test")]),
    ({"max_text_len": 0}, None),
])
async def test_capabilities_prevent_unsupported_send(ctx, make_send, adapter, caps, content):
    request = make_send(**({"content": content} if content else {}))
    operations = []
    def handle(req):
        operations.append(req.method)
        return httpx.Response(200, json=caps)
    adapter(handle)
    assert (await ctx.outbound.send(request)).status == "failed"
    assert operations == ["GET"]
    ctx.gate.notify_owner.assert_awaited_once()


@pytest.mark.parametrize("limit, size", [(4000, 8000), (10000, 13000)])
async def test_long_text_preserves_order_and_original_send_id(ctx, make_send, adapter, limit, size):
    paragraph = "甲" * 3000 + "。\n\n"
    original = paragraph + "乙" * (size - len(paragraph))
    request = make_send(content=[SendContent(type="text", text=original)])
    posted = []

    def handle(req):
        if req.method == "GET":
            return httpx.Response(200, json={"max_text_len": limit})
        posted.append(json.loads(req.content))
        return httpx.Response(200, json={"channel_message_id": "sent-long"})

    adapter(handle)
    assert (await ctx.outbound.send(request)).status == "sent"
    wire, = posted
    assert wire["snd_id"] == request.id
    texts = [part["text"] for part in wire["content"]]
    assert "".join(texts) == original
    if limit == 4000:
        assert texts[0] == paragraph and all(len(text) <= limit for text in texts)
    ctx.gate.notify_owner.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_only_config_never_calls_adapter(ctx, make_send, adapter):
    from hypo_agent.schema import PlaceTarget
    request = make_send(target=PlaceTarget(place="sim_wechat_owner:teacher-direct"))
    def handle(req):
        pytest.fail("只读渠道不能调用发送适配器")
    adapter(handle)
    result = await ctx.outbound.send(request)
    assert result.status == "failed" and result.last_error.code == "forbidden"
    ctx.gate.notify_owner.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["approved", "sending", "unknown"])
async def test_deleted_channel_pending_send_fails_and_notifies(ctx, make_send, adapter, status):
    request = make_send(status=status)
    ctx.store.sends.put(request)
    ctx.store.set_send_route(request.id, "sim_qq:project-group")
    ctx.config.current.channels.channels = [c for c in ctx.config.current.channels.channels if c.id != "sim_qq"]
    adapter(lambda req: pytest.fail("已删除渠道不能发起 HTTP"))
    await ctx.outbound.reconcile()
    result = ctx.store.sends.require(request.id)
    assert result.status == "failed" and result.last_error.code == "not_found"
    ctx.gate.notify_owner.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_notification_does_not_notify_recursively(ctx, make_send, adapter):
    request = make_send(kind="notify_owner")
    adapter(lambda req: httpx.Response(403, json={"code": "forbidden", "message": "不能发送", "retryable": False}))
    result = await ctx.outbound.send(request)
    assert result.status == "failed" and result.attempts == 1
    ctx.gate.notify_owner.assert_not_called()
