from urllib.parse import parse_qs

import pytest

from adapters.wechat.tests.fake_hypo_wechat import agent_message
from hypo_agent.schema import AgentError, Label, Place, PlaceCard
from .test_contact_requests import invoke, new_delivery, owner_message, wechat

GROUP = "900@chatroom"
KEY = "wechat:" + GROUP


def event_in_group(ctx, delivery):
    event = owner_message(ctx, delivery, channel="wechat", place=Place(id=GROUP, kind="group", title="项目组"))
    event.dedup_key = "wechat:up-2"
    event.seen_from = "assistant"
    ctx.store.events.put(event)
    return event


async def test_raw_history_query_context_and_no_inbox_backfill(ctx, wechat):
    _, upstream = wechat
    node = ctx.nodes.director()
    delivery = new_delivery(ctx, node, lambda d: [event_in_group(ctx, d)], reply_place=KEY)
    event = delivery.events[0]
    rows = [agent_message(i, GROUP, "wxid_friend", text)
            for i, text in enumerate(["讨论", "开会", "散会"], 1)]
    upstream.messages["wechat", GROUP] = rows
    upstream.details["wechat", "up-2"] = rows[1]

    async def read(name, /, **args):
        return (await invoke(ctx, node, delivery, "capability.call", name,
                             {"capability_id": "wechat." + name, "args": args}))["data"]

    page = await read("messages", query="会", limit=1)
    assert page["items"] == rows[1:2] and page["nextCursor"] == "1"
    found = await read("search", q="会", cursor=page["nextCursor"], place_key=KEY)
    assert found["items"] == rows[2:] and found["source"] == "agent-wechat"
    assert found["searchScope"] == "saved_history"
    message = await read("message", message_id="up-2")
    assert message["id"] == "up-2"
    context = await read("context", evt_id=event.id, before=1, after=0)
    assert context["items"] == rows[:2] and context["coverage"] == "saved_history_partial"
    assert not ctx.store.events.list(dedup_key="wechat:up-1")
    assert not ctx.store.events.list(dedup_key="wechat:up-3")
    assert not upstream.send_calls


async def test_scoped_reads_reject_wrong_place_and_invisible_event(ctx, wechat):
    _, upstream = wechat
    node = next(n for n in ctx.store.nodes.list() if n.kind == "manager")
    delivery = new_delivery(ctx, node, lambda d: [], reply_place="wechat:other")
    event = event_in_group(ctx, delivery)
    for name, args in (("context", {"evt_id": event.id}), ("messages", {"place_key": KEY}),
                       ("members", {"place_key": KEY}), ("contacts", {}), ("resolve_target", {"name": "小林"})):
        with pytest.raises(AgentError) as err:
            await invoke(ctx, node, delivery, "capability.call", name,
                         {"capability_id": "wechat." + name, "args": args})
        assert err.value.error.code == "forbidden"
    assert not upstream.requests
    upstream.details["wechat", "up-2"] = agent_message(2, GROUP, "wxid_friend", "原话")
    with pytest.raises(AgentError, match="会话"):
        await invoke(ctx, node, delivery, "capability.call", "wrong-place",
                     {"capability_id": "wechat.message", "args": {"message_id": "up-2"}})


async def test_directory_and_ambiguous_resolution_never_send(ctx, wechat, active_delivery):
    _, upstream = wechat
    node, delivery = active_delivery
    upstream.contacts["wechat"] = [{"id": i, "displayName": "小林", "remark": i} for i in ("wxid_1", "wxid_2")]
    upstream.members["wechat", GROUP] = [dict(row, conversationId=GROUP) for row in upstream.contacts["wechat"]]
    upstream.conversations["wechat"] = [{"id": GROUP, "kind": "group", "metadata": {"unreadCount": 3}}]

    async def read(name, /, **args):
        return (await invoke(ctx, node, delivery, "capability.call", name,
                             {"capability_id": "wechat." + name, "args": args}))["data"]

    people = await read("contacts", query="小林", cursor="a+b/c=")
    assert people["items"][0]["remark"] == "wxid_1"
    assert parse_qs(upstream.requests[-1][2])["cursor"] == ["a+b/c="]
    rooms = await read("conversations", channel_id="wechat")
    assert rooms["items"][0]["metadata"]["unreadCount"] == 3
    members = await read("members", place_key=KEY)
    assert members["items"] == upstream.members["wechat", GROUP]
    targets = await read("resolve_target", name="小林")
    assert targets["targetId"] is None and targets["status"] == "ambiguous"
    assert targets["candidates"] == people["items"]
    assert not upstream.send_calls


async def test_tool_quotes_visible_event_mentions_once_and_replays(ctx, wechat):
    adapter, upstream = wechat
    node = ctx.nodes.director()
    delivery = new_delivery(ctx, node, lambda d: [event_in_group(ctx, d)], reply_place=KEY)
    node.base_labels = [Label(info_class="chitchat")]
    ctx.store.nodes.put(node)
    ctx.store.places.put(PlaceCard(place_key=KEY, title="项目组", kind="group", speak_policy="authorized"))
    adapter.remember_message_ref("wechat", GROUP, agent_message(2, GROUP, "wxid_friend", "原话"))
    args = {"target": {"place": KEY}, "content": [{"type": "text", "text": t} for t in ("收到", "谢谢")],
            "reply_to": delivery.events[0].id, "mentions": ["wxid_friend"]}
    result = await invoke(ctx, node, delivery, "outbox.send", "reply", args)
    assert result["status"] == "sent", result
    assert result == await invoke(ctx, node, delivery, "outbox.send", "reply", args)
    first, second = upstream.send_calls
    assert first["quote"] == {"messageId": "up-2", "serverId": "2"}
    assert first["mentions"] == {"userIds": ["wxid_friend"]}
    assert "quote" not in second and "mentions" not in second
    saved = ctx.store.sends.require(result["snd_id"])
    assert saved.content[0].reply_to == "up-2" and saved.content[0].mentions == ["wxid_friend"]
    with pytest.raises(AgentError, match="会话"):
        await invoke(ctx, node, delivery, "outbox.send", "wrong", {
            **args, "target": {"place": "wechat:other@chatroom"}, "confirm_cross_place": True})
    assert len(upstream.send_calls) == 2


async def test_failed_explicit_reply_reports_cause_to_tool(ctx, wechat, monkeypatch):
    from unittest.mock import AsyncMock

    adapter, upstream = wechat
    node = ctx.nodes.director()
    node.base_labels = [Label(info_class="chitchat")]
    ctx.store.nodes.put(node)
    delivery = new_delivery(ctx, node, lambda d: [event_in_group(ctx, d)], reply_place=KEY)
    ctx.store.places.put(PlaceCard(place_key=KEY, title="项目组", kind="group", speak_policy="authorized"))
    adapter.remember_message_ref("wechat", GROUP, agent_message(2, GROUP, "wxid_friend", "原话"))
    upstream.reject_quote_code = "unsupported_quote_type"
    monkeypatch.setattr(ctx.gate, "notify_owner", AsyncMock())
    args = {"target": {"place": KEY}, "content": [{"type": "text", "text": "收到"}],
            "reply_to": delivery.events[0].id}
    result = await invoke(ctx, node, delivery, "outbox.send", "rejected", args)
    assert result["status"] == "failed" and "unsupported_quote_type" in result["reason"], result
    assert len(upstream.send_calls) == 1


async def test_manager_delivered_single_reference_cannot_expand_to_whole_room(ctx, wechat):
    _, upstream = wechat
    node = next(n for n in ctx.store.nodes.list() if n.kind == "manager")
    delivery = new_delivery(ctx, node, lambda d: [event_in_group(ctx, d)], reply_place="wechat:other")
    upstream.details["wechat", "up-2"] = agent_message(2, GROUP, "wxid_friend", "单条原话")
    args = {"evt_id": delivery.events[0].id}
    result = await invoke(ctx, node, delivery, "capability.call", "one",
                          {"capability_id": "wechat.message", "args": args})
    assert result["data"]["text"] == "单条原话"
    for key in ("context", "members", "messages"):
        with pytest.raises(AgentError) as err:
            await invoke(ctx, node, delivery, "capability.call", key,
                         {"capability_id": "wechat." + key, "args": args})
        assert err.value.error.code == "forbidden"
    assert len(upstream.requests) == 1


async def test_owner_channel_reads_local_history_but_cannot_send(ctx, wechat, active_delivery):
    from adapters.wechat.tests.fake_hypo_wechat import local_message
    from hypo_agent.config.models import Channel

    _, upstream = wechat
    node, delivery = active_delivery
    ctx.config.current.channels.channels.append(Channel(
        id="wechat_owner", endpoint="http://adapter/wechat_owner", token="core-owner",
        seen_from="owner", self_account="wxid_owner"))
    place = "wechat_owner:" + GROUP
    rows = [local_message(7, GROUP, "wxid_friend", "大号原库")]
    upstream.messages["wechat-local", GROUP] = rows
    result = await invoke(ctx, node, delivery, "capability.call", "history", {
        "capability_id": "wechat.messages", "args": {"place_key": place}})
    assert result["data"]["items"] == rows
    with pytest.raises(AgentError, match="只读"):
        await invoke(ctx, node, delivery, "outbox.send", "reply", {
            "target": {"place": place}, "content": [{"type": "text", "text": "回复"}], "reply_to": rows[0]["id"]})
    assert not upstream.send_calls
