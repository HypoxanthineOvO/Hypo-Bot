import asyncio
import json
from unittest.mock import AsyncMock, Mock
import httpx
import pytest
from hypo_agent.schema import FileRef, SendContent, OwnerTarget


def add_file(ctx, path="reports/progress.txt"):
    ref = FileRef(id="fil_wire", path=path, name="进展.txt", mime="text/plain", size=12,
                  labels=[], origin="cap_test")
    ctx.store.files.put(ref)
    return ref


@pytest.mark.asyncio
async def test_file_is_expanded_before_real_outbound_calls_adapter(ctx, make_send, adapter, monkeypatch):
    ref = add_file(ctx)
    monkeypatch.setattr(ctx.gate, "resolve_topic", Mock(return_value=None), raising=False)
    payloads = []
    def handle(req):
        if req.method == "GET":
            return httpx.Response(200, json={"can_send_file": True})
        payloads.append(json.loads(req.content))
        return httpx.Response(200, json={"channel_message_id": "one"})
    adapter(handle)
    result = await ctx.outbound.send(make_send(content=[SendContent(type="file", file_id=ref.id)]))
    assert result.status == "sent"
    assert payloads[0]["content"][0] == {"type": "file", "file_id": ref.id, "text": None,
        "path": ref.path, "name": ref.name, "mime": ref.mime, "size": ref.size}


async def test_only_file_posts_extend_adapter_timeout(ctx, make_send, adapter):
    timeouts = {"GET": [], "text": [], "file": []}

    def handle(req):
        timeout = req.extensions["timeout"]
        if req.method == "GET":
            timeouts["GET"].append(timeout)
            if req.url.path.endswith("/capabilities"):
                return httpx.Response(200, json={"can_send_file": True})
            return httpx.Response(200, json={"state": "sent", "channel_message_id": "reconciled"})
        files = sum(part["type"] == "file" for part in json.loads(req.content)["content"])
        timeouts["file" if files else "text"].append(timeout)
        if files == 5:
            raise httpx.ReadTimeout("查询上一笔发送", request=req)
        return httpx.Response(200, json={"channel_message_id": "sent"})

    adapter(handle)
    ctx.http.timeout = httpx.Timeout(20.0, connect=3.0)
    attachment = SendContent(type="file", file_id=add_file(ctx).id)
    five_files = make_send(content=[SendContent(type="text", text="附件说明"), *([attachment] * 5)])
    for request in (make_send(), make_send(content=[attachment]), five_files):
        assert (await ctx.outbound.send(request)).status == "sent"

    default = {"connect": 3.0, "read": 20.0, "write": 20.0, "pool": 20.0}
    assert timeouts["GET"] == [default, {**default, "read": 10.0, "write": 10.0, "pool": 10.0}]
    assert timeouts["text"] == [default]
    single, multiple = timeouts["file"]
    assert 20.0 < single["read"] < multiple["read"]
    assert single["connect"] == multiple["connect"] == 5.0
    assert multiple["read"] <= 75.0 and multiple["read"] + timeouts["GET"][-1]["read"] < 95.0


@pytest.mark.parametrize("outcome", ["pending", "not_sent", "partial", "partial_details"])
async def test_foreground_media_timeout_does_not_post_again(ctx, make_send, adapter, outcome):
    request = make_send(content=[SendContent(type="file", file_id=add_file(ctx).id)])
    operations = []

    def handle(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send_file": True})
        operations.append(req.method)
        if req.method == "POST":
            raise httpx.ReadTimeout("测试超时", request=req)
        if outcome == "partial":
            return httpx.Response(409, json={"code": "duplicate", "message": "微信已发送部分内容，其余内容发送失败",
                                           "retryable": False})
        if outcome == "partial_details":
            details = {"accepted_parts": 1, "failed_kind": "image", "file_index": 0, "confirmed_not_sent": True}
            return httpx.Response(409, headers={"X-Hypo-Partial-Send": json.dumps(details)},
                                  json={"code": "duplicate", "message": "第 2 段失败（image_decode_limit）"})
        headers = {"X-Hypo-Send-Outcome": "not_sent"} if outcome == "not_sent" else {}
        return httpx.Response(200, headers=headers, json={"state": "not_seen"})

    adapter(handle)
    sent = await ctx.outbound.send(request)
    assert sent.status == ("unknown" if outcome == "pending" else "failed") and sent.attempts == 1
    assert ctx.store.sends.require(request.id).status == sent.status
    if outcome != "pending":
        await ctx.outbound.reconcile()
    assert operations == ["POST", "GET"]
    if outcome == "partial":
        assert "只送达了一部分" in ctx.gate.notify_owner.await_args.args[1]
    if outcome == "partial_details":
        assert "第 2 段失败（image_decode_limit）" in ctx.gate.notify_owner.await_args.args[1]


@pytest.mark.parametrize(("disconnect_after", "query_after", "capabilities_after"), [
    (65.0, 0.6, 0.0),
    (14.0, 7.0, 0.0),
    (14.0, 1.0, 6.0),
])
async def test_foreground_media_disconnect_defers_replay(ctx, make_send, adapter, monkeypatch,
                                                        disconnect_after, query_after, capabilities_after):
    loop = asyncio.get_running_loop()
    real_time = loop.time
    elapsed = 0.0
    monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
    ctx.config.current.runtime.retries = 1
    attachment = SendContent(type="file", file_id=add_file(ctx).id)
    request = make_send(content=[attachment] * 5)
    posts, queries = [], []

    def handle(req):
        nonlocal elapsed
        if req.url.path.endswith("/capabilities"):
            if posts:
                elapsed += capabilities_after
            return httpx.Response(200, json={"can_send_file": True})
        if req.method == "POST":
            posts.append(json.loads(req.content)["snd_id"])
            assert req.extensions["timeout"]["read"] == 75.0
            if len(posts) == 1:
                elapsed += disconnect_after
                raise httpx.RemoteProtocolError("模拟适配器断连", request=req)
            elapsed += 65.0
            return httpx.Response(200, json={"channel_message_id": "replayed"})
        queries.append(req.url.path.rsplit("/", 1)[1])
        elapsed += query_after
        return httpx.Response(200, json={"state": "not_seen"})

    adapter(handle)
    started_at = loop.time()
    result = await ctx.outbound.send(request)
    assert loop.time() - started_at < 95.0
    assert result.id == request.id and result.status == "unknown"
    assert posts == queries == [request.id]
    saved = ctx.store.sends.require(request.id)
    assert saved.status == "unknown" and saved.attempts == 1
    assert ctx.outbound.query_state(saved)["attempts"] == 1

    await ctx.outbound.reconcile()
    assert posts == queries == [request.id, request.id]
    assert ctx.store.sends.require(request.id).status == "sent"
    assert ctx.outbound.query_state(saved) is None


async def test_definite_failure_does_not_pause_past_foreground_deadline(ctx, make_send, adapter, monkeypatch):
    pause = AsyncMock()
    monkeypatch.setattr(ctx.outbound, "pause", pause)
    posts = []

    def handle(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        posts.append(req.method)
        return httpx.Response(429, headers={"X-Hypo-Send-Outcome": "not_sent"},
            json={"code": "rate_limited", "message": "稍后再试", "retryable": True, "retry_after_s": 100})

    adapter(handle)
    result = await ctx.outbound.send(make_send())
    assert result.status == "failed" and result.last_error.code == "rate_limited"
    assert posts == ["POST"]
    pause.assert_not_awaited()


async def test_short_foreground_deadline_caps_capabilities_post_and_query(ctx, make_send, adapter):
    request = make_send(content=[SendContent(type="file", file_id=add_file(ctx).id)])
    routes = [request.target.place]
    operations = []

    def handle(req):
        timeout = req.extensions["timeout"]
        operations.append(req.method)
        assert 0 < timeout["connect"] == timeout["read"] <= 2.0
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send_file": True})
        if req.method == "POST":
            raise httpx.RemoteProtocolError("测试断连", request=req)
        return httpx.Response(200, json={"state": "sent", "channel_message_id": "confirmed"})

    adapter(handle)
    result = await ctx.outbound.drive(request, routes, timeout=2.0)
    assert result.status == "sent" and result.channel_message_id == "confirmed"
    assert operations == ["GET", "POST", "GET"]


@pytest.mark.asyncio
async def test_missing_file_ref_fails_whole_message_without_post(ctx, make_send, adapter, monkeypatch):
    monkeypatch.setattr(ctx.gate, "resolve_topic", Mock(return_value=None), raising=False)
    operations = []
    def handle(req):
        operations.append(req.method)
        return httpx.Response(200, json={"can_send_file": True})
    adapter(handle)
    request = make_send(content=[SendContent(type="text", text="不要单独发送这一段"),
                                 SendContent(type="file", file_id="fil_missing")])
    result = await ctx.outbound.send(request)
    assert result.status == "failed" and "附件" in result.last_error.message
    assert "POST" not in operations
    assert any("附件" in str(entry.detail) for entry in ctx.store.journal.list() if entry.module == "A4")


@pytest.mark.asyncio
@pytest.mark.parametrize("supports", [True, False])
async def test_topic_is_resolved_per_place_and_only_sent_if_supported(ctx, make_send, adapter, monkeypatch, supports):
    resolver = Mock(return_value="topic-projects")
    monkeypatch.setattr(ctx.gate, "resolve_topic", resolver, raising=False)
    payloads = []
    def handle(req):
        if req.method == "GET":
            return httpx.Response(200, json={"supports_topics": supports})
        payloads.append(json.loads(req.content))
        return httpx.Response(200, json={"channel_message_id": "one"})
    adapter(handle)
    request = make_send(target=OwnerTarget(owner_tier="info", topic="项目进展"))
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda r: ["sim_qq:owner-direct"])
    assert (await ctx.outbound.send(request)).status == "sent"
    resolver.assert_called_once_with(request, "sim_qq:owner-direct")
    assert payloads[0].get("topic") == ("topic-projects" if supports else None)
    if not supports:
        assert "topic" not in payloads[0]


async def test_wechat_reply_survives_replay_and_only_appears_at_top_level(ctx, make_send):
    from hypo_agent.outbound.payload import prepare
    from hypo_agent.schema import AdapterCapabilities, PlaceTarget, SendRequest

    route = "wechat:11@chatroom"
    part = SendContent(type="text", text="一二三四五", reply_to={"messageId": "up-5"}, mentions=["wxid_5"])
    request = make_send(target=PlaceTarget(place=route), content=[part])
    caps = AdapterCapabilities(max_text_len=2)
    first = prepare(ctx, request, route, caps)
    saved = SendRequest.model_validate_json(request.model_dump_json())
    wire = prepare(ctx, saved, route, caps, replay=True).model_dump()
    assert first.model_dump() == wire
    assert wire["reply_to"] == {"messageId": "up-5"} and wire["mentions"] == ["wxid_5"]
    assert len(wire["content"]) == 3
    assert all("reply_to" not in row and "mentions" not in row for row in wire["content"])
