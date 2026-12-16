import pytest
from hypo_agent.schema import Ask, Delivery, DeliveryPerson, new_id
from hypo_agent.runtime.processing import failure_note
from hypo_agent.runtime.tests.test_batch_completion import batch


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [False, True])
@pytest.mark.parametrize("status,expected", [("finished", "done"), ("failed", "failed"), ("cancelled", "failed")])
async def test_settlement_waits_only_for_blocking_open_questions(ctx, blocked, status, expected):
    item = batch(ctx)
    node = ctx.nodes.director()
    ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=item.id, node_id=node.id,
                                    events=[], expect="note", status=status))
    ask = Ask(id=new_id("ask"), code=991, trace_id=item.id, from_node=node.id, question="是否发出？",
        context={"who": "主任", "where": "项目", "quote": "待发", "guess": "需要确认"},
        options=["同意", "拒绝"], urgency="now", expires_at=ctx.now(), blocks={"snd_id": "snd_pending"} if blocked else None)
    ctx.store.asks.put(ask)
    assert (await ctx.runtime.settle_batch(item.id)).status == ("routed" if blocked else expected)
    ask.status = "answered"
    ctx.store.asks.put(ask)
    if blocked:
        ctx.store.db.execute("INSERT INTO meta VALUES(?,?)", (f"gate:ask_done:{ask.id}", "true"))
    assert (await ctx.runtime.settle_batch(item.id)).status == expected
    before = len(ctx.store.journal.list(trace_id=item.id))
    assert (await ctx.runtime.settle_batch(item.id)).status == expected
    assert len(ctx.store.journal.list(trace_id=item.id)) == before


@pytest.mark.asyncio
async def test_settle_missing_batch_and_pending_deliveries(ctx):
    assert await ctx.runtime.settle_batch("bat_missing") is None
    item = batch(ctx)
    node = ctx.nodes.director()
    queued = Delivery(id=new_id("dlv"), trace_id=item.id, node_id=node.id, events=[], expect="note")
    ctx.store.deliveries.put(queued)
    assert (await ctx.runtime.settle_batch(item.id)).status == "routed"


def test_director_failure_note_keeps_origin_audience(ctx):
    node = next(node for node in ctx.store.nodes.list() if node.kind == "manager")
    person = DeliveryPerson(person_id="ps_origin", name="原发言人", level=2)
    source = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id, events=[], expect="reply",
                      person=person, reply_place="sim_qq:project-group", status="failed")
    note = failure_note(ctx, source)
    assert note.origin_dlv_id == source.id
    assert note.person == source.person and note.reply_place == source.reply_place
