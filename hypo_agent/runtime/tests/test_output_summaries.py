import pytest
from hypo_agent.schema import Delivery, new_id


@pytest.mark.asyncio
async def test_empty_text_is_skipped_and_turn_end_says_delivery_finished(ctx):
    node = ctx.nodes.director()
    item = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id,
                    events=[], expect="note", status="submitted")
    ctx.store.deliveries.put(item)
    ctx.runtime.backend.script = lambda *args: [
        {"type": "text", "data": {"text": ""}},
        {"type": "text", "data": {"text": "   "}},
        {"type": "text", "data": {"text": "GPU进展有2条"}}]
    ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    await ctx.runtime.submit(ref, item)
    await ctx.runtime._consume(ref, node.id)
    entries = [entry for entry in ctx.store.journal.list(trace_id=item.trace_id)
               if entry.action == "session_output"]
    assert [entry.summary for entry in entries] == ["GPU 进展有 2 条", "会话处理完这次派送"]
    assert ctx.store.session_cursors.require(ref).seq == 4
    assert ctx.store.deliveries.require(item.id).status == "finished"


@pytest.mark.asyncio
async def test_delivery_summary_spaces_node_name(ctx):
    node = ctx.nodes.director()
    node.name = "GPU项目2"
    ctx.store.nodes.put(node)
    item = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id, events=[], expect="note")
    ctx.store.deliveries.put(item)
    await ctx.runtime._execute(item)
    assert any(entry.summary == "正在把派送交给 GPU 项目 2"
               for entry in ctx.store.journal.list(trace_id=item.trace_id))
