import asyncio
import json
import httpx
import pytest
from hypo_agent.schema import *


@pytest.fixture
async def slow_notice(ctx, adapter_mock):
    ready, release = asyncio.Event(), asyncio.Event()
    async def handle(request):
        if request.method == "POST" and request.url.path.endswith("/v1/send"):
            if json.loads(request.content)["snd_id"].startswith("snd_notice_"):
                ready.set()
                await release.wait()
        return adapter_mock.handle(request)
    await ctx.http.aclose()
    ctx.http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    yield ready, release
    release.set()
    await ctx.runtime.stop()


def source(ctx):
    node = next(n for n in ctx.store.nodes.list() if "GPU" in n.name)
    person = next(p for p in ctx.store.persons.list() if p.name == "小李")
    delivery = Delivery(id=new_id("dlv"), trace_id="system", node_id=node.id,
        events=[], expect="reply", status="finished", reply_place="sim_qq:project-group",
        person=DeliveryPerson(person_id=person.id, name=person.name, level=1))
    delivery.events = [Event(id=new_id("evt"), kind="message", dedup_key=new_id("evt"),
        occurred_at=ctx.now(), received_at=ctx.now(), bat_id="system", channel_id="sim_qq",
        place=Place(id="project-group", kind="group", title="项目群"))]
    ctx.store.deliveries.put(delivery)
    return node, delivery


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,terminal", [("同意", "sent"), ("拒绝", "blocked")])
async def test_send_early_console_answer_survives_slow_notice_return(ctx, slow_notice, choice, terminal):
    node, delivery = source(ctx)
    ready, release = slow_notice
    request = SendRequest(id=new_id("snd"), trace_id="system", from_node=node.id, dlv_id=delivery.id,
        kind="say", target=PlaceTarget(place="sim_qq:project-group"),
        content=[SendContent(type="text", text="项目文件摘要")], content_hash="summary",
        extra_labels=[Label(info_class="project_file", node_id=node.id)])
    task = asyncio.create_task(ctx.gate.submit(request))
    try:
        await asyncio.wait_for(ready.wait(), 1)
        ask = next(a for a in ctx.store.asks.list() if a.blocks)
        await asyncio.wait_for(ctx.gate.answer(ask.id, choice, None, "console"), 1)
        assert ctx.store.sends.require(request.id).status == terminal
        release.set()
        result = await task
        assert result.status == terminal and ctx.store.sends.require(request.id).status == terminal
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,terminal", [("同意", "ok"), ("拒绝", "denied")])
async def test_capability_early_answer_can_resume_before_slow_notice_returns(ctx, slow_notice, choice, terminal):
    node, delivery = source(ctx)
    ready, release = slow_notice
    capability = next(c for c in ctx.capability.list() if c.id == "payments.records.query")
    capability.gate = "ask"
    call = CapCall(id=new_id("cap"), trace_id="system", dlv_id=delivery.id, from_node=node.id,
        capability_id=capability.id, args={"month": "2026-11"}, status="received")
    task = asyncio.create_task(ctx.capability.call(call))
    try:
        await asyncio.wait_for(ready.wait(), 1)
        ask = next(a for a in ctx.store.asks.list() if a.blocks)
        await asyncio.wait_for(ctx.gate.answer(ask.id, choice, None, "console"), 1)
        assert ctx.store.cap_calls.require(call.id).status == terminal
        release.set()
        result = await task
        assert result.status == terminal and ctx.store.cap_calls.require(call.id).status == terminal
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
