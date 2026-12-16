import json
from unittest.mock import Mock
import httpx
import pytest
from hypo_agent.schema import FileRef, OwnerTarget, PlaceTarget, SendContent


@pytest.mark.asyncio
async def test_fallback_resolves_its_own_topic(ctx, make_send, adapter, monkeypatch):
    request = make_send(target=OwnerTarget(owner_tier="info", topic="项目进展"))
    routes = ["sim_qq:owner-direct", "sim_tg:owner-direct"]
    monkeypatch.setattr(ctx.gate, "resolve_target", lambda r: routes)
    resolver = Mock(side_effect=lambda req, route: "primary" if route == routes[0] else "fallback")
    monkeypatch.setattr(ctx.gate, "resolve_topic", resolver, raising=False)
    topics = []
    def handle(req):
        if req.method == "GET":
            return httpx.Response(200, json={"supports_topics": True})
        topics.append(json.loads(req.content)["topic"])
        if len(topics) == 1:
            return httpx.Response(403, json={"code": "forbidden", "message": "拒绝发送"})
        return httpx.Response(200, json={"channel_message_id": "one"})
    adapter(handle)
    assert (await ctx.outbound.send(request)).status == "sent"
    assert topics == ["primary", "fallback"] and resolver.call_count == 2
    assert ctx.store.get_send_route(request.id) == routes[1]


@pytest.mark.parametrize("policy, legacy, status", [
    ("silent", True, "failed"), ("authorized", False, "sent"), (None, False, "failed"),
])
async def test_outbound_respects_new_silent_policy_and_legacy_values(ctx, make_send, adapter, policy, legacy, status):
    place = ctx.store.places.require("sim_qq:project-group")
    place.speak_policy, place.allow_assistant_speak = policy, legacy
    ctx.store.places.put(place)
    methods = []

    def handle(req):
        methods.append(req.method)
        body = {"can_send": True} if req.method == "GET" else {"channel_message_id": "fake-message"}
        return httpx.Response(200, json=body)

    adapter(handle)
    result = await ctx.outbound.send(make_send(target=PlaceTarget(place=place.place_key)))
    assert result.status == status
    assert ("POST" in methods) == (status == "sent")
    if status == "failed":
        assert result.last_error.code == "forbidden"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/outside.txt", "../outside.txt", "folder/../outside.txt", "folder\\outside.txt"])
async def test_invalid_file_ref_path_cannot_be_sent(ctx, make_send, adapter, monkeypatch, path):
    monkeypatch.setattr(ctx.gate, "resolve_topic", Mock(return_value=None), raising=False)
    ctx.store.files.put(FileRef(id="fil_bad_path", path=path, name="文件.txt", mime="text/plain",
                               size=1, labels=[], origin="cap_test"))
    methods = []
    def handle(req):
        methods.append(req.method)
        return httpx.Response(200, json={"can_send_file": True})
    adapter(handle)
    request = make_send(content=[SendContent(type="file", file_id="fil_bad_path")])
    result = await ctx.outbound.send(request)
    assert result.status == "failed" and result.last_error.code == "invalid_request"
    assert "POST" not in methods


@pytest.mark.asyncio
async def test_unknown_without_original_topic_never_guesses_default_destination(ctx, make_send, adapter, monkeypatch):
    request = make_send(target=OwnerTarget(owner_tier="info", topic="项目进展"), status="unknown", attempts=1)
    ctx.store.sends.put(request)
    ctx.store.set_send_route(request.id, "sim_qq:owner-direct")
    monkeypatch.setattr(ctx.gate, "resolve_topic", Mock(side_effect=AssertionError("不能重新解析")), raising=False)
    methods = []
    def handle(req):
        methods.append(req.method)
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"supports_topics": True})
        return httpx.Response(200, json={"state": "not_seen"})
    adapter(handle)
    await ctx.outbound.reconcile()
    result = ctx.store.sends.require(request.id)
    assert result.status == "failed" and "原发送话题" in result.last_error.message
    assert "POST" not in methods


async def test_owner_person_uses_gate_preview_for_actual_send(ctx, make_send, adapter_mock):
    from hypo_agent.schema import PersonTarget

    owner = ctx.owner()
    ctx.config.current.notify.info.place_id = "owner-selected"
    request = make_send(target=PersonTarget(person_id=owner.id))
    preview = ctx.gate.resolve_target(request)
    result = await ctx.outbound.send(request)
    assert result.status == "sent"
    assert ctx.store.get_send_route(result.id) == preview[0]
    assert next(iter(adapter_mock.sent.values()))[0].place_id == "owner-selected"
