import json

import httpx
import pytest

from adapters.qq import create_app
from adapters.qq.tests.conftest import write_config
from adapters.qq.tests.fake_hypo_qq import qq_message
from hypo_agent.config.models import Channel
from hypo_agent.schema import AgentError, Place, PlaceCard, Sender
from .test_contact_requests import invoke, new_delivery, owner_message


GROUP = "group:100"
KEY = "qq_owner:" + GROUP
MID = "group:g1:7"


@pytest.fixture
async def qq_reader(ctx, tmp_path):
    config_dir, config = write_config(tmp_path, "http://127.0.0.1:6280")
    channel = Channel(id="qq_owner", endpoint="http://adapter/qq_owner", token="core-owner",
                      seen_from="owner", self_account="owner")
    ctx.config.current.channels.channels.append(channel)
    message = qq_message(7, GROUP, "peer", "讨论")
    message["metadata"].update(groupCard="同事", path="/private/file", signedUrl="internal")
    person = {"accountId": "qq-local", "id": "peer", "displayName": "林", "remark": "同事"}
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.path.startswith("/v1/accounts/qq-local/")
        assert request.extensions["timeout"]["read"] >= 15
        if request.url.params.get("cursor") == "expired":
            return httpx.Response(400, json={"code": "INVALID_CURSOR"})
        if request.url.path.endswith("/resolve-target"):
            assert request.method == "POST" and json.loads(request.content) == {"name": "林"}
            return httpx.Response(200, json={"status": "unique", "targetId": "peer", "candidates": [person]})
        assert request.method == "GET"
        if request.url.path.endswith("/" + MID):
            return httpx.Response(200, json=message)
        if request.url.path.endswith("/members"):
            rows = [dict(person, conversationId=GROUP)]
        elif request.url.path.endswith("/contacts"):
            rows = [person]
        elif request.url.path.endswith("/conversations"):
            rows = [{"id": GROUP, "title": "项目群", "accountId": "qq-local"}]
        else:
            rows = [message]
        return httpx.Response(200, json={"items": rows, "coverage": "saved_history", "targetIndex": 0,
                                        "searchScope": "saved_history", "nextCursor": "a+b/c="})

    app = create_app(config_dir=config_dir, data_dir=tmp_path / "qq", qq_config=config, run_loop=False,
                     source_transport=httpx.MockTransport(handle), env={})
    previous = ctx.http
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http:
        ctx.http = http
        try:
            yield message, requests
        finally:
            ctx.http = previous


def group_event(ctx, delivery, channel="qq_owner", room=GROUP, mid=MID):
    event = owner_message(ctx, delivery, channel=channel, place=Place(id=room, kind="group", title="项目群"),
                          sender=Sender(account="peer", display_name="同事"))
    event.dedup_key = channel + ":" + mid
    event.seen_from = "owner" if channel == "qq_owner" else "assistant"
    ctx.store.events.put(event)
    return event


async def test_read_all_qq_queries_without_inbox_side_effects(ctx, qq_reader):
    _, requests = qq_reader
    node = ctx.nodes.director()
    delivery = new_delivery(ctx, node, lambda d: [], reply_place=KEY)

    async def read(resource, **args):
        result = await invoke(ctx, node, delivery, "capability.call", resource,
                              {"capability_id": "qq." + resource, "args": args})
        assert result["data"]["channel_id"] == "qq_owner"
        return result["data"]

    page = await read("messages", query="讨论", limit=1)
    assert page["items"][0]["groupCard"] == "同事"
    assert "metadata" not in page["items"][0] and "private" not in str(page)
    assert requests[-1].url.params["conversationId"] == GROUP
    found = await read("search", q="讨论", cursor=page["nextCursor"])
    assert requests[-1].url.params["cursor"] == "a+b/c=" and found["searchScope"] == "saved_history"
    assert (await read("message", message_id=MID))["text"] == "讨论"
    context = await read("context", message_id=MID, before=1, after=0)
    assert context["targetIndex"] == 0 and context["coverage"] == "saved_history"
    assert requests[-1].url.path.endswith("/messages/" + MID + "/context")
    assert (await read("members"))["scope"] == "历史发言人"
    assert (await read("contacts"))["items"][0]["remark"] == "同事"
    assert (await read("conversations"))["items"][0]["id"] == GROUP
    assert (await read("resolve_target", name="林"))["targetId"] == "peer"
    assert not ctx.store.events.list(dedup_key="qq_owner:" + MID)
    with pytest.raises(AgentError, match="INVALID_CURSOR.*重新翻页"):
        await invoke(ctx, node, delivery, "capability.call", "expired",
                     {"capability_id": "qq.messages", "args": {"cursor": "expired"}})


async def test_visible_single_event_never_grants_directory_or_history(ctx, qq_reader):
    _, requests = qq_reader
    ctx.config.current.gate.enforce_label_levels = True
    node = next(n for n in ctx.store.nodes.list() if n.kind == "manager")
    delivery = new_delivery(ctx, node, lambda d: [group_event(ctx, d)], reply_place="qq_owner:other")
    args = {"evt_id": delivery.events[0].id}
    result = await invoke(ctx, node, delivery, "capability.call", "one", {"capability_id": "qq.message", "args": args})
    assert result["data"]["id"] == MID
    for key in ("context", "messages", "members", "contacts", "conversations", "resolve_target"):
        with pytest.raises(AgentError) as error:
            await invoke(ctx, node, delivery, "capability.call", key, {"capability_id": "qq." + key, "args": args})
        assert error.value.error.code == "forbidden"
    assert len(requests) == 1


@pytest.mark.parametrize("field,value", [("accountId", "other"), ("conversationId", "group:other"), ("id", "other")])
async def test_context_rechecks_account_conversation_and_target(ctx, qq_reader, field, value):
    message, _ = qq_reader
    message[field] = value
    node = ctx.nodes.director()
    delivery = new_delivery(ctx, node, lambda d: [], reply_place=KEY)
    with pytest.raises(AgentError) as error:
        await invoke(ctx, node, delivery, "capability.call", "context",
                     {"capability_id": "qq.context", "args": {"message_id": MID}})
    assert error.value.error.code == "forbidden"


async def test_bot_binding_prepares_visible_quote_and_never_calls_personal_refetch(ctx, monkeypatch):
    node = ctx.nodes.director()
    channel = Channel(id="team", endpoint="http://adapter:18436/team", seen_from="assistant",
                      self_account="bot", token="fixture")
    ctx.config.current.channels.channels.append(channel)
    key = "team:room"
    ctx.store.places.put(PlaceCard(place_key=key, kind="group", title="项目群"))
    delivery = new_delivery(ctx, node, lambda d: [group_event(ctx, d, "team", "room", "original")], reply_place=key)
    event = delivery.events[0]
    with pytest.raises(AgentError, match="不支持补拉"):
        await invoke(ctx, node, delivery, "capability.call", "fetch",
                     {"capability_id": "qq.attachment.fetch", "args": {"evt_id": event.id}})
    requests = []

    async def capture(request):
        requests.append(request)
        raise AgentError("forbidden", "截获请求")

    monkeypatch.setattr(ctx.gate, "submit", capture)
    args = {"target": {"place": key}, "content": [{"type": "text", "text": t} for t in ("收到", "谢谢")],
            "reply_to": event.id, "mentions": ["peer"]}
    with pytest.raises(AgentError, match="截获请求"):
        await invoke(ctx, node, delivery, "outbox.send", "reply", args)
    request, = requests
    assert event.id in request.source_refs
    assert request.content[0].reply_to == "original" and request.content[0].mentions == ["peer"]
    assert request.content[1].reply_to is None and request.content[1].mentions is None
    with pytest.raises(AgentError, match="会话"):
        await invoke(ctx, node, delivery, "outbox.send", "wrong", {
            **args, "target": {"place": "team:other"}, "mentions": None, "confirm_cross_place": True})


async def test_legacy_inner_id_never_matches_qqnt_local_tail(ctx, active_delivery):
    _, delivery = active_delivery
    original = group_event(ctx, delivery, mid="group:g1:99")
    reply = group_event(ctx, delivery)
    reply.reply_to = "99"
    assert ctx.store.resolve_reply_target(reply) is None
    reply.reply_to = "group:g1:99"
    assert ctx.store.resolve_reply_target(reply).evt_id == original.id


async def test_qqbot_recall_send_detail_and_status_capabilities(ctx, monkeypatch):
    from hypo_agent.schema import PlaceTarget, SendContent, SendRequest

    node = ctx.nodes.director()
    channel = Channel(id="qqbot_live", endpoint="http://adapter:18436/qqbot_live", seen_from="assistant",
                      self_account="bot", token="fixture")
    ctx.config.current.channels.channels.append(channel)
    place = "qqbot_live:G_OPENID"
    ctx.store.places.put(PlaceCard(place_key=place, kind="group", title="项目群"))
    delivery = new_delivery(ctx, node, lambda d: [group_event(ctx, d, "qqbot_live", "G_OPENID", "m1")],
                            reply_place=place)
    send = SendRequest(id="snd_bot_1", trace_id=delivery.trace_id, from_node=node.id, dlv_id=delivery.id,
                       kind="say", target=PlaceTarget(place=place),
                       content=[SendContent(type="text", text="测试")], content_hash="h1", status="sent")
    ctx.store.sends.put(send)
    ctx.store.set_send_route(send.id, place)

    calls = []

    async def fake_call(_ctx, ch, method, path, body=None):
        calls.append((ch.id, method, path))
        return {"ok": True, "path": path}

    monkeypatch.setattr("hypo_agent.tools.qq_query.adapter_call", fake_call)
    r1 = await invoke(ctx, node, delivery, "capability.call", "c1",
                      {"capability_id": "qqbot.recall", "args": {"snd_id": "snd_bot_1"}})
    r2 = await invoke(ctx, node, delivery, "capability.call", "c2",
                      {"capability_id": "qqbot.send_detail", "args": {"snd_id": "snd_bot_1"}})
    r3 = await invoke(ctx, node, delivery, "capability.call", "c3",
                      {"capability_id": "qqbot.status", "args": {"place_key": place}})
    r4 = await invoke(ctx, node, delivery, "capability.call", "c4",
                      {"capability_id": "qqbot.status", "args": {"channel_id": "qqbot_live"}})
    assert all(r["status"] == "ok" for r in (r1, r2, r3, r4))
    assert calls == [
        ("qqbot_live", "DELETE", "/v1/send/snd_bot_1"),
        ("qqbot_live", "GET", "/v1/send/snd_bot_1/detail"),
        ("qqbot_live", "GET", "/v1/groups/G_OPENID/status"),
        ("qqbot_live", "GET", "/v1/status"),
    ]
    ctx.config.current.routing.director_lanes = 1
    ctx.config.version += 1
    lane = ctx.nodes.lanes()[0]
    lane_dlv = new_delivery(ctx, lane, lambda d: [group_event(ctx, d, "qqbot_live", "G_OPENID", "m2")],
                            reply_place=place)
    with pytest.raises(AgentError, match="不能操作其他节点"):
        await invoke(ctx, lane, lane_dlv, "capability.call", "c5",
                     {"capability_id": "qqbot.recall", "args": {"snd_id": "snd_bot_1"}})



@pytest.mark.parametrize("review", [False, True])
async def test_qq_assistant_quote_mentions_catalog_attachment_and_recall(ctx, tmp_path, review):
    from adapters.qq.tests.fake_hypo_qq import FakeState, make_app, SEND_TOKEN
    from hypo_agent.schema import Label, SendContent
    from hypo_agent.stickers.catalog import Sticker
    from hypo_agent.stickers.settings import supports_stickers
    from hypo_agent.stickers.tests.test_stickers import GIF, add_stickers
    from hypo_agent.tools.attachments import attachment_adapter

    node = ctx.nodes.director()
    node.base_labels = [Label(info_class="chitchat")]
    ctx.store.nodes.put(node)
    channel = Channel(id="qq", endpoint="http://adapter:18434/qq", seen_from="assistant",
                      self_account="123", token="core-assistant")
    ctx.config.current.channels.channels.append(channel)
    assert attachment_adapter(channel, ctx) == "qq"
    key = "qq:" + GROUP
    mid = f"milky:{GROUP}:73"
    ctx.store.places.put(PlaceCard(place_key=key, kind="group", title="群聊", speak_policy="authorized"))
    delivery = new_delivery(ctx, node, lambda d: [group_event(ctx, d, "qq", GROUP, mid)], reply_place=key)
    root = ctx.stickers.catalog().root
    root.mkdir(parents=True, exist_ok=True)
    (root / "test.gif").write_bytes(GIF)
    cloud = [dict(kind="saved", stickerId="wx"), dict(kind="pack", stickerId="wx2", packId="pack")]
    add_stickers(ctx, Sticker(id="local", creator="saved", source={"kind": "file", "path": "test.gif"},
                              scopes=["global"], literal="你好", usage_note="打招呼"),
                 *(Sticker(id=source["kind"], creator=source["kind"], source=source,
                           scopes=["global"], literal="微信表情") for source in cloud))
    token = tmp_path / "small-send"
    token.write_text(SEND_TOKEN)
    config_dir, config = write_config(tmp_path, "http://127.0.0.1:6280", channels=[
        dict(channel_id="qq", account="qq-small", allow_send=True, send_allowlist=[GROUP],
             send_token_file=str(token), allow_send_files=True)])
    upstream = FakeState()
    upstream.attachments["qq-small", mid] = [
        dict(id="a", kind="image", name="a.gif", status="available", mimeType="image/gif")]
    upstream.attachment_content["qq-small", "a"] = GIF, "image/gif"
    app = create_app(config_dir=config_dir, data_dir=ctx.store.path / "qq", qq_config=config, run_loop=False,
                     source_transport=httpx.ASGITransport(app=make_app(upstream)),
                     send_transport=httpx.ASGITransport(app=make_app(upstream)), env={})
    previous = ctx.http
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http:
        ctx.http = http
        try:
            caps = await ctx.outbound.adapter_capabilities(channel)
            assert supports_stickers(channel, caps)
            candidates = ctx.stickers.screening(key, ctx.stickers.settings(), caps=caps)
            assert [item.id for item in candidates] == ["local"]
            for source in cloud:
                for selector in (dict(sticker_id=source["kind"]), dict(source=source)):
                    with pytest.raises(AgentError, match="不支持该云端表情"):
                        ctx.stickers.resolve(SendContent(type="sticker", **selector), key, caps=caps)
            favorite = SendContent(type="sticker", source=dict(kind="saved", stickerId="cf_favorite"))
            assert ctx.stickers.resolve(favorite, key, caps=caps).source == favorite.source
            args = {"target": {"place": key}, "content": [{"type": "text", "text": "收到"},
                    {"type": "sticker", "sticker_id": "local"}],
                    "reply_to": delivery.events[0].id, "mentions": ["qq:456"]}
            if review:
                upstream.outcomes = ["needs_review"]
            sent = await invoke(ctx, node, delivery, "outbox.send", "qq-reply", args)
            if review:
                assert sent["status"] == "unknown", sent
                pending = ctx.store.sends.require(sent["snd_id"])
                assert not await ctx.outbound.query(pending, key)
                assert ctx.outbound.query_state(pending)["needs_review"] is True
                assert len(upstream.tasks) == 1
                return
            assert sent["status"] == "sent", sent
            first, second = [t["payload"] for t in upstream.tasks.values()]
            assert first["quote"] == {"messageId": mid} and first["mentions"]["users"] == ["456"]
            assert second["kind"] == "sticker" and second["path"] == str(root / "test.gif")
            fetched = await invoke(ctx, node, delivery, "capability.call", "qq-fetch", {
                "capability_id": "qq.attachment.fetch", "args": {"evt_id": delivery.events[0].id}})
            assert fetched["data"]["attachments"][0]["file_id"].startswith("fil_")
            recalled = await invoke(ctx, node, delivery, "capability.call", "qq-recall", {
                "capability_id": "qq.recall", "args": {"snd_id": sent["snd_id"]}})
            assert [p["result"] for p in recalled["data"]["parts"]] == ["recalled", "recalled"]
            assert upstream.recalls == [f"milky:{GROUP}:1", f"milky:{GROUP}:2"]
            caps.can_send = False
            with pytest.raises(AgentError, match="只读"):
                await invoke(ctx, node, delivery, "outbox.send", "qq-disabled", args)
        finally:
            ctx.http = previous
