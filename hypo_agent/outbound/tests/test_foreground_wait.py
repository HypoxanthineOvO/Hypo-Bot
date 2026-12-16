import asyncio
import json

import httpx
import pytest

from hypo_agent.outbound import engine
from hypo_agent.schema import AgentError, ToolInvocation

TARGET = "sim_wechat:owner-direct"


def outbox(delivery, call_id, body):
    return ToolInvocation(dlv_id=delivery.id, tool_call_id=call_id, name="outbox.send",
                          arguments={"target": {"place": TARGET}, "content": [{"type": "text", "text": body}]})


async def test_stuck_adapter_returns_unknown_quickly_and_send_finishes_in_background(
        ctx, active_delivery, monkeypatch):
    monkeypatch.setattr(engine, "FOREGROUND_WAIT_S", 0.3)
    node, delivery = active_delivery
    release = asyncio.Event()
    posts = []

    async def adapter(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        if req.method == "POST":
            posts.append(json.loads(req.content)["snd_id"])
            await release.wait()
            return httpx.Response(200, json={"channel_message_id": "late-receipt"})
        return httpx.Response(200, json={"state": "not_seen"})

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(adapter))
    body = "明天下午三点的组会改到信息楼二楼会议室，记得带上周的实验记录和新跑出来的对比曲线，张老师会一起听。"
    loop = asyncio.get_running_loop()
    started = loop.time()
    loop.call_later(10, release.set)
    result = await ctx.tools.invoke(node.id, outbox(delivery, "first", body))
    elapsed = loop.time() - started

    assert elapsed < 2.0
    assert result["status"] == "unknown"
    assert "严禁重发" in result["reason"]
    assert posts == [result["snd_id"]]
    assert ctx.store.sends.require(result["snd_id"]).status == "sending"
    assert any(entry.detail and entry.detail.get("reason") == "foreground_wait"
               for entry in ctx.store.journal.list(trace_id=delivery.trace_id))

    # While the original POST is still in flight, a reworded retry is rejected instead of double-posting.
    with pytest.raises(AgentError) as rejected:
        await ctx.tools.invoke(node.id, outbox(delivery, "retry", body + "谢谢"))
    assert rejected.value.error.code == "duplicate"

    release.set()
    await ctx.gate.drain_background()
    saved = ctx.store.sends.require(result["snd_id"])
    assert saved.status == "sent" and saved.channel_message_id == "late-receipt"
    assert posts == [result["snd_id"]]


async def test_fast_adapter_still_returns_final_status_in_foreground(ctx, active_delivery, monkeypatch):
    monkeypatch.setattr(engine, "FOREGROUND_WAIT_S", 5.0)
    node, delivery = active_delivery
    result = await ctx.tools.invoke(node.id, outbox(delivery, "fast", "收到，我晚点回复你。"))
    assert result["status"] == "sent"
    assert ctx.store.sends.require(result["snd_id"]).status == "sent"


def test_foreground_wait_is_short_and_wider_for_files():
    from hypo_agent.schema import SendContent, SendRequest
    text = SendRequest(id="snd_a", trace_id="t", from_node="core", kind="say",
                       target={"place": TARGET}, content=[SendContent(type="text", text="x")], content_hash="h")
    file = text.model_copy(update={"content": [SendContent(type="file", file_id="fil_x")]})
    assert engine.foreground_wait(text) <= 15.0
    assert engine.foreground_wait(text) < engine.foreground_wait(file) <= 20.0


async def test_late_direct_success_after_foreground_unknown_sends_recovered_note(ctx, active_delivery, monkeypatch):
    monkeypatch.setattr(engine, "FOREGROUND_WAIT_S", 0.2)
    ctx.config.current.runtime.notify_recovered_sends = True
    node, delivery = active_delivery
    release = asyncio.Event()

    async def adapter(req):
        if req.url.path.endswith("/capabilities"):
            return httpx.Response(200, json={"can_send": True})
        if req.method == "POST":
            await release.wait()
            return httpx.Response(200, json={"channel_message_id": "late"})
        return httpx.Response(200, json={"state": "not_seen"})

    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(adapter))
    notes = []

    async def deliver(note):
        notes.append(note)
        return note

    monkeypatch.setattr(ctx.runtime, "deliver", deliver)
    result = await ctx.tools.invoke(node.id, outbox(delivery, "late", "下午的答辩改到三楼报告厅，请提前十分钟到场签到。"))
    assert result["status"] == "unknown"
    release.set()
    await ctx.gate.drain_sends()
    assert ctx.store.sends.require(result["snd_id"]).status == "sent"
    assert [note.facts["type"] for note in notes] == ["send_recovered"]
    assert notes[0].facts["result"] == "sent" and notes[0].node_id == node.id


async def test_gate_stop_drains_sends_before_their_voice_tasks(ctx, monkeypatch):
    order = []
    release = asyncio.Event()

    async def send(request):
        await release.wait()
        order.append("send")
        ctx.gate.spawn_voice_announce(request)
        return request

    async def voice(request):
        order.append("voice")

    monkeypatch.setattr(ctx.gate, "_maybe_voice_announce", voice)
    task = asyncio.create_task(send(None))
    ctx.gate.send_tasks.add(task)
    task.add_done_callback(ctx.gate.send_tasks.discard)
    asyncio.get_running_loop().call_later(0.05, release.set)
    await ctx.gate.stop()
    assert order == ["send", "voice"]


@pytest.mark.parametrize("topics_supported", [True, False])
async def test_order_by_actual_topic_and_independent_routes(ctx, make_send, adapter, topics_supported):
    from hypo_agent.schema import OwnerTarget, PlaceTarget

    release = asyncio.Event()
    started = []
    first_post, other_post = asyncio.Event(), asyncio.Event()
    route = "sim_tg:owner-direct"
    ctx.config.current.notify.info.topics.update({"甲": "01", "同甲": "1", "乙": "2"})
    first, second, other = [make_send(target=OwnerTarget(owner_tier="info", topic=t))
                            for t in ("甲", "同甲", "乙")]
    independent = make_send(target=PlaceTarget(place=TARGET))

    async def handle(req):
        if req.method == "GET":
            return httpx.Response(200, json={"supports_topics": topics_supported})
        snd_id = json.loads(req.content)["snd_id"]
        started.append(snd_id)
        if snd_id == first.id:
            first_post.set()
            await release.wait()
        if snd_id == independent.id:
            other_post.set()
        return httpx.Response(200, json={"channel_message_id": snd_id})

    adapter(handle)
    runs = [asyncio.create_task(ctx.outbound.send(first))]
    try:
        await asyncio.wait_for(first_post.wait(), 2)
        assert ctx.store.get_send_route(first.id) == route
        runs.extend(asyncio.create_task(ctx.outbound.send(item)) for item in (second, other, independent))
        await asyncio.wait_for(other_post.wait(), 2)
        assert second.id not in started
        assert (other.id in started) == topics_supported
    finally:
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*runs), 2)
    assert all(result.status == "sent" for result in results)
    assert started.index(first.id) < started.index(second.id)
    if not topics_supported:
        assert started.index(second.id) < started.index(other.id)
    assert not ctx.outbound.target_locks


async def test_failure_notice_can_send_back_to_same_target(ctx, adapter):
    from hypo_agent.schema import PlaceTarget, SendContent, SendRequest, new_id

    request = SendRequest(id=new_id("snd"), trace_id="system", from_node="core", kind="say",
        target=PlaceTarget(place="sim_tg:owner-direct"), content=[SendContent(type="text", text="原消息")],
        content_hash="first", status="approved")
    posts = []

    def handle(req):
        if req.method == "GET":
            return httpx.Response(200, json={"can_send": True})
        posts.append(json.loads(req.content)["snd_id"])
        if len(posts) == 1:
            return httpx.Response(403, json={"code": "forbidden", "message": "拒绝"})
        return httpx.Response(200, json={"channel_message_id": "notice"})

    adapter(handle)
    assert (await asyncio.wait_for(ctx.outbound.send(request), 2)).status == "failed"
    assert len(posts) == 2 and ctx.store.sends.require(posts[1]).status == "sent"


async def test_slow_first_capability_check_cannot_reorder_sends(ctx, make_send, adapter):
    from hypo_agent.schema import PlaceTarget

    checking, release = asyncio.Event(), asyncio.Event()
    posts = []
    first, second = make_send(), make_send()
    other = make_send(target=PlaceTarget(place=TARGET))

    async def handle(req):
        if req.method == "GET":
            if not checking.is_set():
                checking.set()
                await release.wait()
            return httpx.Response(200, json={"can_send": True})
        posts.append(json.loads(req.content)["snd_id"])
        return httpx.Response(200, json={"channel_message_id": posts[-1]})

    adapter(handle)
    runs = [asyncio.create_task(ctx.outbound.send(first))]
    try:
        await asyncio.wait_for(checking.wait(), 2)
        runs.append(asyncio.create_task(ctx.outbound.send(second)))
        await asyncio.wait_for(ctx.outbound.send(other), 2)
        assert posts == [other.id]
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*runs), 2)
    assert posts == [other.id, first.id, second.id]
    assert not ctx.outbound.route_locks and not ctx.outbound.target_locks
