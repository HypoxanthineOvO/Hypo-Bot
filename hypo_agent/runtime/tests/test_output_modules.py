import pytest
from hypo_agent.schema import SessionEvent, new_id
from hypo_agent.runtime.tests.activity_support import activity_delivery


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,owner,module", [("director", True, "C1"), ("director", False, "C2"),
                                              ("manager", True, "D1"), ("chat", True, "D3")])
async def test_all_session_outputs_use_caller_activity_module(ctx, kind, owner, module):
    node, item = activity_delivery(ctx, kind, owner)
    ctx.runtime.backend.script = lambda *args: [{"type": "text", "data": {"text": "已处理"}}]
    ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    await ctx.runtime.submit(ref, item)
    await ctx.runtime._consume(ref, node.id)
    entries = [entry for entry in ctx.store.journal.list(trace_id=item.trace_id) if entry.action == "session_output"]
    assert len(entries) == 2 and all(entry.module == module for entry in entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("owner,module", [(True, "C1"), (False, "C2")])
async def test_director_note_output_keeps_first_owner_origin(ctx, owner, module):
    node, source = activity_delivery(ctx, owner=owner)
    item = source.model_copy(update={"id": new_id("dlv"), "expect": "note", "origin_dlv_id": source.id,
                                     "tags": None})
    ctx.store.deliveries.put(item)
    ctx.runtime.backend.script = lambda *args: [{"type": "text", "data": {"text": "已读回告"}}]
    ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    await ctx.runtime.submit(ref, item)
    await ctx.runtime._consume(ref, node.id)
    assert all(entry.module == module for entry in ctx.store.journal.list(trace_id=item.trace_id)
               if entry.action == "session_output")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,owner,module", [("director", True, "C3"), ("chat", False, "D3")])
async def test_malformed_tool_events_still_use_caller_and_action_module(ctx, kind, owner, module):
    node, item = activity_delivery(ctx, kind, owner)
    async def events(ref, after):
        yield SessionEvent(session_ref=ref, seq=1, type="tool_call", dlv_id=item.id,
                           data={"name": "task.open", "arguments": {}})
    ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    ctx.runtime.events = events
    await ctx.runtime._consume(ref, node.id)
    entry = next(entry for entry in ctx.store.journal.list(trace_id=item.trace_id) if entry.action == "tool_call")
    assert entry.module == module
