import pytest
from hypo_agent.schema import Ask, Delivery, new_id
from hypo_agent.runtime.tests.test_batch_completion import batch


def pending_question(ctx, status):
    item = batch(ctx)
    node = ctx.nodes.director()
    source = Delivery(id=new_id("dlv"), trace_id=item.id, node_id=node.id,
                      events=[], expect="reply", status="finished")
    ctx.store.deliveries.put(source)
    ask = Ask(id=new_id("ask"), code=992, trace_id=item.id, from_node=node.id, question="确认吗？",
        context={"who": "主任", "where": "项目", "quote": "待发", "guess": "需确认"},
        options=["同意", "拒绝"], urgency="now", expires_at=ctx.now(),
        status=status, blocks={"snd_id": "snd_pending"})
    ctx.store.asks.put(ask)
    return item, source, ask


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["answered", "expired"])
@pytest.mark.parametrize("marker", [None, "false", '"true"', "1", "invalid-json"])
async def test_closed_blocking_ask_waits_for_actual_gate_completion(ctx, status, marker):
    item, _, ask = pending_question(ctx, status)
    if marker is not None:
        ctx.store.db.execute("INSERT INTO meta VALUES(?,?)", (f"gate:ask_done:{ask.id}", marker))
    assert (await ctx.runtime.settle_batch(item.id)).status == "routed"
    ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (f"gate:ask_done:{ask.id}", "true"))
    assert (await ctx.runtime.settle_batch(item.id)).status == "done"


@pytest.mark.asyncio
async def test_gate_completion_marker_does_not_skip_queued_note(ctx):
    item, source, ask = pending_question(ctx, "answered")
    assert (await ctx.runtime.settle_batch(item.id)).status == "routed"
    note = Delivery(id=new_id("dlv"), trace_id=item.id, node_id=source.node_id, events=[],
                    expect="note", origin_dlv_id=source.id)
    ctx.store.deliveries.put(note)
    ctx.store.db.execute("INSERT INTO meta VALUES(?,?)", (f"gate:ask_done:{ask.id}", "true"))
    assert (await ctx.runtime.settle_batch(item.id)).status == "routed"
    note.status = "finished"
    ctx.store.deliveries.put(note)
    assert (await ctx.runtime.settle_batch(item.id)).status == "done"


@pytest.mark.asyncio
async def test_open_blocking_question_remains_pending_even_with_marker(ctx):
    item, _, ask = pending_question(ctx, "open")
    ctx.store.db.execute("INSERT INTO meta VALUES(?,?)", (f"gate:ask_done:{ask.id}", "true"))
    assert (await ctx.runtime.settle_batch(item.id)).status == "routed"
