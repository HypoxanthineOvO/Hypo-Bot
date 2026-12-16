import asyncio
import pytest
from hypo_agent.schema import Delivery, DeliveryPerson, DeliverDetail, ToolCallDetail, new_id
from hypo_agent.runtime.tests.test_contract import settled


@pytest.mark.asyncio
async def test_full_delivery_records_actual_public_details(ctx, adapter_mock, monkeypatch):
    node = next(node for node in ctx.store.nodes.list() if node.name == "GPU 模拟器项目")
    person = next(person for person in ctx.store.persons.list() if any(
        relation.node_id == node.id and relation.level == 2 for relation in person.relations))
    delivery = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id, events=[], expect="reply",
        reply_place="sim_qq:project-group", origin_dlv_id="dlv_origin", person=DeliveryPerson(
            person_id=person.id, name=person.name, level=2))
    ctx.config.current.gate.dry_run = False
    calls = [
        ("capability.call", {"capability_id": "project.sessions.recent", "args": {}}),
        ("archive.read", {"id": "obj_00000000000000000000000001"}),
        ("outbox.send", {"target": {"place": "sim_qq:project-group"}, "content": [
            {"type": "text", "text": "已查到项目进展。"}]})]
    ctx.runtime.backend.script = lambda *args: [{"type": "tool_call", "data": {
        "name": name, "arguments": arguments}} for name, arguments in calls]
    original = ctx.runtime.ensure
    async def delayed(*args):
        await asyncio.sleep(.02)
        return await original(*args)
    monkeypatch.setattr(ctx.runtime, "ensure", delayed)
    try:
        await ctx.runtime.deliver(delivery)
        assert (await settled(ctx, ctx.runtime, delivery)).status == "finished"
        entries = sorted(ctx.store.journal.list(trace_id=delivery.trace_id), key=lambda item: (item.at, item.id))
        records = [item for item in entries if item.module == "D4" and item.action == "deliver"]
        details = [DeliverDetail.model_validate(item.detail) for item in records]
        assert [item.status for item in details] == ["queued", "submitted", "finished"]
        assert all(item.node.id == node.id and item.node.name == node.name and item.dlv_id == delivery.id
                   and item.expect == "reply" and item.origin_dlv_id == "dlv_origin" for item in details)
        assert details[1].queued_ms >= 20 and details[2].queued_ms == details[1].queued_ms
        tool_entries = [item for item in entries if item.module == "D1" and item.action == "tool_call"]
        assert len(tool_entries) == 3
        for entry, (name, arguments) in zip(tool_entries, calls):
            detail = ToolCallDetail.model_validate(entry.detail)
            assert detail.tool_name == name and detail.arguments == arguments
            assert not detail.duplicate and detail.latency_ms == entry.duration_ms and detail.result
        assert tool_entries[0].detail["result"]["status"] == "ok"
        assert tool_entries[1].detail["result"]["item"]["data"]["title"] == "GPU 模拟器"
        send = ctx.store.sends.list(dlv_id=delivery.id)[0]
        assert tool_entries[2].detail["result"]["snd_id"] == send.id
    finally:
        await ctx.runtime.stop()
