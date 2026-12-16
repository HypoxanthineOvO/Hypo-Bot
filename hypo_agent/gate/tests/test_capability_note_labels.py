import asyncio
import pytest
from hypo_agent.schema import *
from hypo_agent.gate import build


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["approved", "restart_before_note", "replay_note", "rebuild_before_note"])
@pytest.mark.parametrize("classified", [True, False])
async def test_approved_capability_note_taints_next_real_outbox_send(ctx, mode, classified):
    node = next(n for n in ctx.store.nodes.list() if "GPU" in n.name)
    junior = next(p for p in ctx.store.persons.list() if p.name == "学弟小王")
    node.session_ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    ctx.store.nodes.put(node)
    capability = next(c for c in ctx.capability.list() if c.id == "payments.records.query")
    capability.gate = "ask"
    if not classified:
        capability.labels = []
    original = Delivery(id=new_id("dlv"), trace_id="system", node_id=node.id,
        events=[], expect="reply", status="finished")
    ctx.store.deliveries.put(original)
    call = await ctx.capability.call(CapCall(id=new_id("cap"), trace_id="system", dlv_id=original.id,
        from_node=node.id, capability_id=capability.id, args={"month": "2026-11"}, status="received"))
    assert call.status == "waiting_ask"
    ask = next(a for a in ctx.store.asks.list() if a.blocks and getattr(a.blocks, "cap_id", None) == call.id)
    deliver = ctx.runtime.deliver
    async def interrupted(delivery):
        raise RuntimeError("模拟重启前未完成回告")
    try:
        if mode == "rebuild_before_note":
            ctx.runtime.set_mode("missing")
        if mode == "restart_before_note":
            ctx.runtime.deliver = interrupted
            with pytest.raises(RuntimeError):
                await ctx.gate.answer(ask.id, "同意", None, "console")
            ctx.runtime.deliver = deliver
            ctx.gate = build(ctx)
            await ctx.gate.resume_decisions()
        else:
            await ctx.gate.answer(ask.id, "同意", None, "console")
        await asyncio.gather(*ctx.runtime.workers.values())
        if mode == "replay_note":
            ctx.gate.meta_put("gate:ask_done:" + ask.id, None)
            await ctx.gate.resume_decisions()
        next_delivery = Delivery(id=new_id("dlv"), trace_id="system", node_id=node.id,
            events=[], expect="reply", status="submitted", reply_place="sim_qq:project-group",
            person=DeliveryPerson(person_id=junior.id, name=junior.name, level=2))
        ctx.store.deliveries.put(next_delivery)
        result = await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=next_delivery.id,
            tool_call_id="after-approval", name="outbox.send", arguments={
                "target": {"place": "sim_qq:project-group"}, "content": [{"type": "text", "text": "付款摘要"}]}))
        assert result["status"] == ("blocked" if classified else "waiting_ask")
        expected = "money" if classified else "unclassified"
        labels = ctx.store.get_delivery_labels("dlv_note_" + ask.id)
        assert sum(label.info_class == expected for label in labels) == 1
        assert sum(label.info_class == expected for label in ctx.store.nodes.require(node.id).seen_labels) == 1
    finally:
        ctx.runtime.deliver = deliver
        await ctx.runtime.stop()
