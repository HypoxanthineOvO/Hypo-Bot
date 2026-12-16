from datetime import timedelta
import threading
from unittest.mock import AsyncMock

import pytest

from hypo_agent.runtime import context_inject
from hypo_agent.runtime.journal import DeliveryQueue
from hypo_agent.runtime.tests.test_batch_completion import batch
from hypo_agent.runtime.tests.test_context_memory_fixes import GROUP, record_event
from hypo_agent.runtime.tests.test_settle_gate_marker import pending_question
from hypo_agent.schema import Delivery, new_id


def test_queue_cold_scan_uses_status_then_appended_rowids(ctx):
    node = ctx.nodes.director()

    def put(status):
        return ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id,
                                                 expect="note", events=[], status=status))

    first = put("queued")
    submitted = put("submitted")
    second = put("queued")
    queue = DeliveryQueue(ctx, node.id)
    sql = []
    ctx.store.db.set_trace_callback(sql.append)
    try:
        assert queue.take().id == submitted.id
        last = put("queued")
        assert [queue.take().id for _ in range(3)] == [first.id, second.id, last.id]
    finally:
        ctx.store.db.set_trace_callback(None)
    statements = [q for q in sql if q.lstrip().startswith("SELECT rowid, id,")]
    cold, warm = [[row[-1] for row in ctx.store.db.execute("EXPLAIN QUERY PLAN " + q)] for q in statements]
    assert any("ix_deliveries_status" in step for step in cold)
    assert any("INTEGER PRIMARY KEY" in step for step in warm)


@pytest.mark.parametrize("change", ["cancel", "new_ref"])
async def test_context_read_is_off_loop_and_does_not_commit_stale_candidate(ctx, monkeypatch, change):
    node = ctx.nodes.director()
    event = record_event(ctx, GROUP, "当前", ctx.now())
    item = Delivery(id=new_id("dlv"), trace_id=event.bat_id, node_id=node.id,
                    expect="note", events=[event], reply_place=GROUP)
    original = ctx.store.run_readonly
    loop_thread = threading.get_ident()

    async def overlap(fn):
        def check(db):
            assert threading.get_ident() != loop_thread
            assert db.execute("PRAGMA query_only").fetchone() == (1,)
            return fn(db)

        result = await original(check)
        assert not ctx.store.db.in_transaction
        if change == "cancel":
            ctx.store.deliveries.put(item.model_copy(update={"status": "cancelled"}))
        else:
            ctx.store.nodes.put(node.model_copy(update={"session_ref": "another"}))
        return result

    monkeypatch.setattr(ctx.store, "run_readonly", overlap)
    submit = AsyncMock()
    monkeypatch.setattr(ctx.runtime.backend, "submit", submit)
    await ctx.runtime.deliver(item)
    await ctx.runtime.workers[node.id]
    submit.assert_not_awaited()
    assert context_inject.load_snapshot(ctx.store, item.id) is None
    assert ctx.store.deliveries.require(item.id).status == ("cancelled" if change == "cancel" else "queued")


def test_injection_window_does_not_hydrate_all_history(ctx, monkeypatch):
    node = ctx.nodes.director()
    start = ctx.now() - timedelta(minutes=10)
    with ctx.store.transaction():
        for i in range(300):
            record_event(ctx, GROUP, str(i), start + timedelta(seconds=i))
    anchor = record_event(ctx, GROUP, "当前", ctx.now())
    delivery = Delivery(id=new_id("dlv"), trace_id=anchor.bat_id, node_id=node.id,
                        expect="note", events=[anchor], reply_place=GROUP)
    loaded = []
    get_many = ctx.store.events.get_many

    def capture(ids):
        result = get_many(ids)
        loaded.extend(result)
        return result

    monkeypatch.setattr(ctx.store.events, "get_many", capture)
    ctx.config.current.runtime.context_max_messages = 12
    context_inject.prepare_context(ctx, node, delivery, "ref")
    assert [m.text for m in delivery.context.recent_messages] == list(map(str, range(288, 300)))
    assert len(loaded) <= 48
    assert "至少" in delivery.context.omitted_summary


async def test_idle_recovery_only_checks_ready_batches(ctx, monkeypatch):
    pending, _, _ = pending_question(ctx, "answered")
    ready = batch(ctx)
    ctx.store.deliveries.put(Delivery(id=new_id("dlv"), trace_id=ready.id, node_id=ctx.nodes.director().id,
                                      events=[], expect="note", status="finished"))
    settle = AsyncMock(wraps=ctx.runtime.settle_batch)
    monkeypatch.setattr(ctx.runtime, "settle_batch", settle)
    await ctx.runtime.run_once(poll_idle=False)
    settle.assert_not_awaited()
    await ctx.runtime.run_once(poll_idle=True)
    settle.assert_awaited_once_with(ready.id)
    assert ctx.store.batches.require(pending.id).status == "routed"
    assert ctx.store.batches.require(ready.id).status == "done"
