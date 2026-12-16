import asyncio
from time import perf_counter
import pytest
from hypo_agent.schema import Delivery, DeliveryPerson, new_id


@pytest.mark.asyncio
@pytest.mark.parametrize("frozen_clock", [False, True])
async def test_tool_start_precedes_its_effects_and_summaries_name_objects(ctx, monkeypatch, frozen_clock):
    if frozen_clock:
        at = ctx.now()
        monkeypatch.setattr(ctx, "now", lambda: at)
    node = next(node for node in ctx.store.nodes.list() if node.name == "GPU 模拟器项目")
    person = next(person for person in ctx.store.persons.list() if any(
        relation.node_id == node.id and relation.level == 2 for relation in person.relations))
    item = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id, events=[],
        expect="reply", status="submitted", reply_place="sim_qq:project-group",
        person=DeliveryPerson(person_id=person.id, name=person.name, level=2))
    ctx.store.deliveries.put(item)
    ctx.config.current.gate.dry_run = False
    script = [
        {"type": "tool_call", "data": {"name": "capability.call", "arguments": {
            "capability_id": "project.sessions.recent", "args": {}}}},
        {"type": "tool_call", "data": {"name": "archive.read", "arguments": {
            "id": "obj_00000000000000000000000001"}}},
        {"type": "tool_call", "data": {"name": "outbox.send", "arguments": {
            "target": {"place": "sim_qq:project-group"}, "content": [
                {"type": "text", "text": "项目进展已查到。"}]}}}]
    ctx.runtime.backend.script = lambda *args: script
    original = ctx.tools.dispatch
    measured, children, starts = {}, {}, {}
    async def tracked(node, delivery, name, args, key):
        before = {entry.id for entry in ctx.store.journal.list(trace_id=delivery.trace_id)}
        starts[name] = ctx.now()
        clock = perf_counter()
        await asyncio.sleep(.02)
        result = await original(node, delivery, name, args, key)
        measured[name] = (perf_counter() - clock) * 1000
        children[name] = [entry.id for entry in ctx.store.journal.list(trace_id=delivery.trace_id)
                          if entry.id not in before and entry.module in {"X1", "E1", "E4", "A4"}]
        return result
    monkeypatch.setattr(ctx.tools, "dispatch", tracked)
    ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    await ctx.runtime.submit(ref, item)
    await ctx.runtime._consume(ref, node.id)
    entries = sorted(ctx.store.journal.list(trace_id=item.trace_id), key=lambda entry: (entry.at, entry.id))
    positions = {entry.id: index for index, entry in enumerate(entries)}
    calls = {entry.detail["tool_name"]: entry for entry in entries if entry.module == "D1"
             and entry.action == "tool_call"}
    assert len(calls) == 3 and children["capability.call"] and children["outbox.send"]
    for name, entry in calls.items():
        assert entry.at <= starts[name]
        assert entry.duration_ms >= measured[name] - 1
        assert entry.duration_ms < measured[name] + 100
        assert all(positions[entry.id] < positions[child] for child in children[name])
    assert "调用能力：查询项目进展" in calls["capability.call"].summary
    assert "读了档案：GPU 模拟器" in calls["archive.read"].summary
    assert "发往 GPU 项目群" in calls["outbox.send"].summary
    assert ctx.store.deliveries.require(item.id).status == "finished"
