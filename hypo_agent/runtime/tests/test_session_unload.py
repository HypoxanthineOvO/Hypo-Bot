import asyncio

import pytest

from hypo_agent.runtime.tests.test_contract import delivery
from hypo_agent.schema import Event, Label, Task, new_id


async def start_session(ctx, node):
    node.session_ref = await ctx.runtime.ensure(node, ctx.nodes.bootstrap(node))
    ctx.store.nodes.put(node)
    return node.session_ref


async def test_rotates_idle_session_and_preserves_core_memory(ctx):
    node = ctx.nodes.director()
    node.seen_labels = [Label(info_class="money")]
    old_ref = await start_session(ctx, node)
    sessionless = [other for other in ctx.store.nodes.list(limit=None) if not other.session_ref]
    assert sessionless

    event = Event(id=new_id("evt"), kind="message", dedup_key="test-session-unload",
                  occurred_at=ctx.now(), received_at=ctx.now(), bat_id=new_id("bat"),
                  content=[{"type": "text", "text": "重建前收到的消息"}])
    ctx.store.events.put(event)
    memory = [ctx.store.objects, ctx.store.guides, ctx.store.quotes, ctx.store.events]
    before = [repo.list(limit=None) for repo in memory]
    assert all(before)

    assert await ctx.runtime.rotate_idle_sessions() == {
        "rotated": [node.id], "skipped_busy": [], "failed": [],
    }

    current = ctx.store.nodes.require(node.id)
    assert current.session_ref and current.session_ref != old_ref
    assert current.seen_labels == []
    assert await ctx.runtime.status(current.session_ref) == "idle"
    assert await ctx.runtime.status(old_ref) == "missing"
    assert [ctx.store.nodes.require(other.id) for other in sessionless] == sessionless
    assert [repo.list(limit=None) for repo in memory] == before
    entries = ctx.store.journal.list(trace_id="system", action="accept", limit=None)
    assert any(entry.module == "D4" and entry.refs.node_id == node.id for entry in entries)


@pytest.mark.parametrize("busy", ["queued", "submitted", "delivery_worker", "background_worker", "backend"])
async def test_preserves_busy_session(ctx, monkeypatch, busy):
    runtime = ctx.runtime
    node = ctx.nodes.director()
    old_ref = await start_session(ctx, node)
    worker = None
    if busy in ("queued", "submitted"):
        item = delivery(ctx, node)
        item.status = busy
        if busy == "submitted":
            item.submitted_at = ctx.now()
        ctx.store.deliveries.put(item)
    elif busy == "delivery_worker":
        worker = runtime.workers[node.id] = asyncio.create_task(asyncio.Event().wait())
    elif busy == "background_worker":
        task = Task(id=new_id("tsk"), trace_id=new_id("bat"), owner_node=node.id,
                    title="正在执行", brief="测试后台任务", status="running", updated_at=ctx.now())
        ctx.store.tasks.put(task)
        worker = runtime.worker_manager.active[task.id] = asyncio.create_task(asyncio.Event().wait())
    else:
        async def busy_status(ref):
            assert ref == old_ref
            return "busy"
        monkeypatch.setattr(runtime.backend, "status", busy_status)

    try:
        assert await runtime.rotate_idle_sessions() == {
            "rotated": [], "skipped_busy": [node.id], "failed": [],
        }
        assert ctx.store.nodes.require(node.id).session_ref == old_ref
        if worker is not None:
            assert not worker.done()
    finally:
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


async def test_continues_after_rebuild_failure(ctx, monkeypatch, caplog):
    runtime = ctx.runtime
    failing, healthy, *_ = ctx.store.nodes.list(limit=None)
    failed_ref = await start_session(ctx, failing)
    healthy_ref = await start_session(ctx, healthy)
    rebuild = runtime.backend.rebuild

    async def fail_one(node, bootstrap):
        if node.id == failing.id:
            raise ConnectionError("不应记录底座异常正文")
        return await rebuild(node, bootstrap)

    monkeypatch.setattr(runtime.backend, "rebuild", fail_one)
    assert await runtime.rotate_idle_sessions() == {
        "rotated": [healthy.id], "skipped_busy": [], "failed": [failing.id],
    }
    assert ctx.store.nodes.require(failing.id).session_ref == failed_ref
    assert ctx.store.nodes.require(healthy.id).session_ref != healthy_ref
    assert f"{failing.id}：ConnectionError" in caplog.text
    assert "不应记录底座异常正文" not in caplog.text


@pytest.mark.parametrize("queue_during", ["lock_wait", "status_probe"])
async def test_rechecks_deliveries_before_rebuild(ctx, monkeypatch, queue_during):
    runtime = ctx.runtime
    node = ctx.nodes.director()
    old_ref = await start_session(ctx, node)
    item = delivery(ctx, node)
    if queue_during == "lock_wait":
        lock = runtime.isolation_locks.setdefault(node.id, asyncio.Lock())
        async with asyncio.TaskGroup() as group:
            async with lock:
                rotation = group.create_task(runtime.rotate_idle_sessions())
                await asyncio.sleep(0)
                ctx.store.deliveries.put(item)
        result = rotation.result()
    else:
        status = runtime.backend.status

        async def queue_while_probing(ref):
            ctx.store.deliveries.put(item)
            return await status(ref)

        monkeypatch.setattr(runtime.backend, "status", queue_while_probing)
        result = await runtime.rotate_idle_sessions()

    assert result == {"rotated": [], "skipped_busy": [node.id], "failed": []}
    assert ctx.store.nodes.require(node.id).session_ref == old_ref


async def test_delivery_arriving_during_rebuild_uses_new_session(ctx, monkeypatch):
    runtime = ctx.runtime
    node = ctx.nodes.director()
    old_ref = await start_session(ctx, node)
    item = delivery(ctx, node)
    rebuilding, finish_rebuild = asyncio.Event(), asyncio.Event()
    rebuild = runtime.backend.rebuild

    async def pause_rebuild(node, bootstrap):
        rebuilding.set()
        await finish_rebuild.wait()
        return await rebuild(node, bootstrap)

    monkeypatch.setattr(runtime.backend, "rebuild", pause_rebuild)
    try:
        async with asyncio.TaskGroup() as group:
            rotation = group.create_task(runtime.rotate_idle_sessions())
            await asyncio.wait_for(rebuilding.wait(), timeout=2)
            await runtime.deliver(item)
            await asyncio.sleep(0)
            assert ctx.store.deliveries.require(item.id).status == "queued"
            finish_rebuild.set()

        assert rotation.result() == {"rotated": [node.id], "skipped_busy": [], "failed": []}
        await asyncio.wait_for(runtime.workers[node.id], timeout=2)
        new_ref = ctx.store.nodes.require(node.id).session_ref
        assert new_ref != old_ref
        assert ctx.store.deliveries.require(item.id).status == "finished"
        assert await runtime.has_delivery(new_ref, item.id) == "finished"
    finally:
        await runtime.stop()
