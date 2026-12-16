import pytest
from hypo_agent.schema import *


@pytest.mark.asyncio
async def test_archive_audience_filter_and_delivery_labels(ctx):
    node = NodeCard(id="nd_chat_test", name="项目群发言人", kind="chat", scope="测试",
                    places=["test:group"])
    ctx.store.nodes.put(node)
    ctx.store.places.put(PlaceCard(place_key="test:group", title="测试群", kind="group", audience_level=2))
    ctx.store.rules.put(Rule(info_class="public_test", min_level=0, scope="global"))
    ctx.store.rules.put(Rule(info_class="private_test", min_level=3, scope="global"))
    for id, labels in [("obj_public", [Label(info_class="public_test")]),
                       ("obj_private", [Label(info_class="private_test")]), ("obj_empty", [])]:
        ctx.store.objects.put(ObjectCard(id=id, type="project", title="测试档案", body="背景",
            labels=labels, source_refs=["evt_test"], version=1, updated_at=ctx.now()))
    delivery = Delivery(id="dlv_chat_test", trace_id="bat_test", node_id=node.id,
        events=[], expect="reply", reply_place="test:group", status="submitted")
    ctx.store.deliveries.put(delivery)
    async def call(name, arguments, key):
        return await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id,
            tool_call_id=key, name=name, arguments=arguments))
    result = await call("archive.search", {"query": "测试档案"}, "search")
    assert [item["id"] for item in result["items"]] == ["obj_public"]
    assert ctx.store.get_delivery_labels(delivery.id) == [Label(info_class="public_test")]
    assert ctx.store.nodes.require(node.id).seen_labels == [Label(info_class="public_test")]
    with pytest.raises(AgentError) as exc:
        await call("archive.read", {"id": "obj_private"}, "read-private")
    assert exc.value.error.code == "forbidden"
    with pytest.raises(AgentError):
        await call("archive.read", {"id": "obj_empty"}, "read-empty")
    with pytest.raises(AgentError) as exc:
        await call("outbox.send", {"target": {"place": "test:other"}, "content": []}, "send")
    assert exc.value.error.code == "forbidden"


@pytest.mark.asyncio
async def test_unlabelled_read_becomes_unclassified(ctx, active_delivery):
    node, delivery = active_delivery
    ctx.store.objects.put(ObjectCard(id="obj_none", type="project", title="无标签", body="背景",
        labels=[], source_refs=["evt_test"], version=1, updated_at=ctx.now()))
    await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="unlabelled",
        name="archive.read", arguments={"id": "obj_none"}))
    assert ctx.store.get_delivery_labels(delivery.id) == [Label(info_class="unclassified")]
    await ctx.runtime.rebuild(node, ctx.nodes.bootstrap(node))
    assert ctx.store.nodes.require(node.id).seen_labels == []
    assert ctx.store.get_delivery_labels(delivery.id) == [Label(info_class="unclassified")]
    await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="unlabelled",
        name="archive.read", arguments={"id": "obj_none"}))
    assert ctx.store.nodes.require(node.id).seen_labels == [Label(info_class="unclassified")]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["archive.read", "archive.search"])
async def test_handoff_keeps_archive_labels_at_recipient_gate(ctx, active_delivery, monkeypatch, name):
    node, delivery = active_delivery
    delivery.reply_place = "test:external"
    ctx.store.deliveries.put(delivery)
    receiver = NodeCard(id="nd_receiver", name="接手节点", kind="manager", scope="测试")
    ctx.store.nodes.put(receiver)
    label = Label(info_class="money")
    ctx.store.objects.put(ObjectCard(id="obj_restricted", type="project", title="受限背景测试",
        body="仅本人可读", labels=[label], source_refs=["evt_test"], version=1, updated_at=ctx.now()))
    arguments = {"id": "obj_restricted"} if name == "archive.read" else {"query": "受限背景测试"}
    await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="read",
        name=name, arguments=arguments))
    assert label in ctx.store.get_delivery_labels(delivery.id)
    assert label in ctx.store.nodes.require(node.id).seen_labels
    if name == "archive.search":
        # 另一轮没重新读档，但转交理由仍可能复述会话早先读到的内容。
        delivery = delivery.model_copy(update={"id": new_id("dlv")})
        ctx.store.deliveries.put(delivery)
        assert not ctx.store.get_delivery_labels(delivery.id)

    async def enqueue(forwarded):
        assert label in ctx.store.get_delivery_labels(forwarded.id)
        forwarded.status = "submitted"
        ctx.store.deliveries.put(forwarded)
        return forwarded

    monkeypatch.setattr(ctx.runtime, "deliver", enqueue)
    result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="handoff",
        name="route.handoff", arguments={"node_id": receiver.id, "reason": "参考刚读到的受限背景"}))
    forwarded = ctx.store.deliveries.require(result["dlv_id"])
    assert forwarded.origin_dlv_id == delivery.id
    ctx.config.current.gate.ask_before_send = False
    result = await ctx.tools.invoke(receiver.id, ToolInvocation(dlv_id=forwarded.id, tool_call_id="send",
        name="outbox.send", arguments={"target": {"place": delivery.reply_place},
            "content": [{"type": "text", "text": "合成测试消息"}]}))
    assert result["status"] == "blocked"
    assert label in ctx.store.sends.require(result["snd_id"]).labels
