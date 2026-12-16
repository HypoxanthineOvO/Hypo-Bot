from fastapi import FastAPI
import httpx
import pytest
import yaml

from adapters.wechat import create_app as wechat_app
from adapters.wechat.tests.conftest import write_config
from adapters.wechat.tests.fake_hypo_wechat import SEND_TOKEN, FakeState, make_app
from hypo_agent.config.models import Channel
from hypo_agent.core.app import install_errors
from hypo_agent.schema import AgentError, Delivery, Event, NodeCard, Place, Sender, ToolInvocation, new_id
from hypo_agent.tools.contact_requests import ACCEPT_ID, LIST_ID


async def invoke(ctx, node, delivery, name, tool_call_id, arguments):
    return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, name=name,
        arguments=arguments, tool_call_id=tool_call_id))


def owner_message(ctx, delivery, *, place=Place(id="owner", kind="direct", title="控制台"), channel="console",
                  sender=Sender(account="console-owner", display_name="本人")):
    at = ctx.now()
    return Event(id=new_id("evt"), kind="message", dedup_key=f"{channel}:{new_id('evt')}", channel_id=channel,
                 place=place, sender=sender, bat_id=delivery.trace_id, occurred_at=at, received_at=at)


def new_delivery(ctx, node, events, *, expect="reply", reply_place="console:owner"):
    delivery = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id, events=[],
                        expect=expect, reply_place=reply_place, status="submitted")
    delivery.events = events(delivery)
    ctx.store.deliveries.put(delivery)
    return delivery


@pytest.fixture
async def wechat(ctx, tmp_path):
    config_dir, wechat_config = write_config(tmp_path, "http://upstream")
    token_file = tmp_path / "send-token"
    token_file.write_text(SEND_TOKEN)
    data = yaml.safe_load(wechat_config.read_text())
    for binding in data["channels"]:
        if binding["channel_id"] == "wechat":
            binding.update(allow_send=True, send_token_file=str(token_file), send_allow_all=True)
    wechat_config.write_text(yaml.safe_dump(data, allow_unicode=True))
    channel = Channel(id="wechat", endpoint="http://adapter/wechat", token="core-assistant",
                      seen_from="assistant", self_account="wxid_assist00000000002")
    ctx.config.current.channels.channels.append(channel)
    core = FastAPI()
    install_errors(core)
    ctx.inbox.register(core)
    upstream = FakeState()
    upstream_app = make_app(upstream)
    app = wechat_app(config_dir=config_dir, data_dir=ctx.store.path / "wechat", wechat_config=wechat_config,
        core_url="http://core", core_http=httpx.AsyncClient(transport=httpx.ASGITransport(app=core)),
        source_transport=httpx.ASGITransport(app=upstream_app),
        send_transport=httpx.ASGITransport(app=upstream_app), run_loop=False, env={})
    app.state.adapter.config.start_from = "beginning"
    previous = ctx.http
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as adapter_http):
        ctx.http = adapter_http
        try:
            yield app.state.adapter, upstream
        finally:
            ctx.http = previous


async def test_friend_request_update_becomes_director_internal_event(ctx, wechat):
    adapter, upstream = wechat
    upstream.add_contact_request("wechat", "req1", version="4", display_name="李四", message="课题组同学")
    upstream.add_friend_event("wechat", "req1")
    await adapter.step()
    event, = ctx.store.events.list(dedup_key="wechat_friend_request:wechat:req1:4")
    assert event.kind == "system"
    assert event.payload["to"] == "director" and event.payload["expect"] == "note"
    assert event.payload["request_id"] == "req1" and event.payload["version"] == "4"
    assert "李四" in event.payload["summary"] and "课题组同学" in event.payload["summary"]
    await adapter.step()
    assert len(ctx.store.events.list(dedup_key="wechat_friend_request:wechat:req1:4")) == 1


async def test_primary_director_lists_and_accepts_after_owner_private_instruction(ctx, wechat):
    _, upstream = wechat
    upstream.add_contact_request("wechat", "req1", version="5")
    node = ctx.nodes.director()
    delivery = new_delivery(ctx, node, lambda d: [owner_message(ctx, d)])

    catalog = await invoke(ctx, node, delivery, "capability.list", "catalog", {"query": "好友申请"})
    assert {cap["id"] for cap in catalog["capabilities"]} == {LIST_ID, ACCEPT_ID, "wechat.contact_requests.send"}
    listed = await invoke(ctx, node, delivery, "capability.call", "list",
                          {"capability_id": LIST_ID, "args": {}})
    assert [item["id"] for item in listed["data"]["items"]] == ["req1"]

    with pytest.raises(AgentError) as stale:
        await invoke(ctx, node, delivery, "capability.call", "stale",
                     {"capability_id": ACCEPT_ID, "args": {"request_id": "req1", "expected_version": "4"}})
    assert stale.value.error.code == "duplicate" and "重新查看" in stale.value.error.message

    accepted = await invoke(ctx, node, delivery, "capability.call", "accept",
                            {"capability_id": ACCEPT_ID, "args": {"request_id": "req1", "expected_version": "5"}})
    assert accepted["data"]["operation"]["state"] == "succeeded"
    calls = [item for item in upstream.contact_accepts if item["expectedVersion"] == "5"]
    assert len(calls) == 1 and calls[0]["idempotency_key"].startswith("hypo-agent:contact-accept:")

    with pytest.raises(AgentError):
        await invoke(ctx, node, delivery, "capability.call", "missing-version",
                     {"capability_id": ACCEPT_ID, "args": {"request_id": "req1"}})


async def test_accept_has_no_delivery_source_restriction(ctx, wechat):
    _, upstream = wechat
    upstream.add_contact_request("wechat", "req1", version="5")
    node = ctx.nodes.director()
    args = {"capability_id": ACCEPT_ID, "args": {"request_id": "req1", "expected_version": "5"}}

    internal = new_delivery(ctx, node, lambda d: [], expect="note", reply_place=None)
    result = await invoke(ctx, node, internal, "capability.call", "internal", args)
    assert result["data"]["state"] == "succeeded"

    stranger = new_delivery(ctx, node, lambda d: [owner_message(
        ctx, d, channel="wechat", place=Place(id="wxid_stranger", kind="direct", title="陌生人"),
        sender=Sender(account="wxid_stranger", display_name="陌生人"))], reply_place="wechat:wxid_stranger")
    result = await invoke(ctx, node, stranger, "capability.call", "stranger", args)
    assert result["data"]["state"] == "succeeded"

    group = new_delivery(ctx, node, lambda d: [owner_message(
        ctx, d, channel="wechat", place=Place(id="123@chatroom", kind="group", title="群"),
        sender=Sender(account="wxid_friend", display_name="群友"))], reply_place="wechat:123@chatroom")
    result = await invoke(ctx, node, group, "capability.call", "group", args)
    assert result["data"]["state"] == "succeeded"
    assert len(upstream.contact_accepts) == 3


async def test_primary_wechat_capabilities(ctx, wechat):
    restricted = {"wechat." + key for key in (
        "contact_requests.list", "contact_requests.accept", "contact_requests.send", "contacts.search",
        "contacts.manage", "contact_labels", "groups.manage", "threads.manage", "moments.list",
        "moments.interact", "moments.post", "forward", "recall")} | {"stickers.cloud"}
    ctx.config.current.routing.director_lanes = 1
    lane, = ctx.nodes.lanes()
    manager = next(node for node in ctx.store.nodes.list() if node.kind == "manager")
    group = Place(id="123@chatroom", kind="group", title="群")
    place = "wechat:" + group.id
    chat = NodeCard(id=new_id("nd"), name="发言人", kind="chat", scope="群聊", places=[place])
    ctx.store.nodes.put(chat)
    for index, node in enumerate([ctx.nodes.director(), lane, manager, chat]):
        delivery = new_delivery(ctx, node, lambda d: [owner_message(
            ctx, d, channel="wechat", place=group, sender=Sender(account="peer", display_name="群友"))],
            reply_place=place)
        if node.kind == "chat":
            with pytest.raises(AgentError) as exc:
                await invoke(ctx, node, delivery, "capability.list", "catalog-chat", {"query": ""})
            assert exc.value.error.code == "forbidden"
        else:
            catalog = await invoke(ctx, node, delivery, "capability.list", f"catalog-{index}", {"query": ""})
            caps = {cap["id"]: cap["gate"] for cap in catalog["capabilities"]}
            assert {"wechat.article", "wechat.attachment.fetch", "wechat.messages", "stickers.list"} <= caps.keys()
            if node.id == ctx.nodes.director().id:
                assert all(caps[key] == "free" for key in restricted)
                continue
            assert restricted.isdisjoint(caps)
        for key in sorted(restricted):
            with pytest.raises(AgentError) as exc:
                await invoke(ctx, node, delivery, "capability.call", f"{key}-{index}",
                             {"capability_id": key, "args": {}})
            assert exc.value.error.code == "forbidden"


async def test_page_outgoing_and_check_pending_then_failed_without_resubmitting(ctx, wechat, monkeypatch):
    _, upstream = wechat
    node = ctx.nodes.director()
    delivery = new_delivery(ctx, node, lambda d: [owner_message(ctx, d)])

    async def lookup(call_id, **args):
        return (await invoke(ctx, node, delivery, "capability.call", call_id,
                             {"capability_id": LIST_ID, "args": args}))["data"]

    for rid in ("a", "b"):
        upstream.add_contact_request("wechat", rid, direction="outgoing", actionable=False)
    upstream.add_contact_request("wechat", "c")
    filters = dict(direction="outgoing", actionable=False, limit=1)
    first = await lookup("first", **filters)
    assert first["items"][0]["id"] == "a"
    second = await lookup("more", **filters, cursor=first["next_cursor"])
    assert second["items"][0]["id"] == "b" and second["next_cursor"] is None

    monkeypatch.setattr("adapters.wechat.friend_requests.OPERATION_POLL_S", ())
    pending = await invoke(ctx, node, delivery, "capability.call", "submit", {
        "capability_id": ACCEPT_ID, "args": {"request_id": "c", "expected_version": "1"}})
    data = pending["data"]
    assert pending["status"] == "ok" and data["state"] == "queued" and data["final"] is False
    operation_id = data["operation_id"]
    upstream.operations["wechat", operation_id].update(state="failed", error={"code": "stale_contact_request"})
    failed = await lookup("status", operation_id=operation_id)
    assert failed["operation_id"] == operation_id and failed["state"] == "failed" and failed["final"]
    assert failed["failure_code"] == "stale_contact_request"
    assert len(upstream.contact_accepts) == 1


@pytest.mark.parametrize("code", ["stale_contact_request", "idempotency_conflict", "other_conflict"])
async def test_conflict_reason_comes_from_wechat_code(ctx, wechat, code):
    _, upstream = wechat
    upstream.accept_error = (409, code)
    node = ctx.nodes.director()
    delivery = new_delivery(ctx, node, lambda d: [owner_message(ctx, d)])
    with pytest.raises(AgentError, match=code) as err:
        await invoke(ctx, node, delivery, "capability.call", "accept", {
            "capability_id": ACCEPT_ID, "args": {"request_id": "c", "expected_version": "1"}})
    assert ("版本已变化" in str(err.value)) == (code == "stale_contact_request")
    assert ("幂等键" in str(err.value)) == (code == "idempotency_conflict")
