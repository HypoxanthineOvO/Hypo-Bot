import asyncio
import threading
import pytest
from hypo_agent.core.assembly import worker
from hypo_agent.schema import Batch, Content, Delivery, Place, PlaceTarget, RawEvent, Sender, SendRequest, now
from hypo_agent.switchboard.state import save


def add_finished_history(repository, sample):
    data = sample.model_dump_json()
    with repository.store.transaction():
        repository.store.db.executemany(
            f"INSERT INTO {repository.table}(id,data) VALUES(?,json_set(?,'$.id',?))",
            ((f"{sample.id}_{index}", data, f"{sample.id}_{index}") for index in range(10000)))


@pytest.mark.asyncio
async def test_core_finds_pending_batch_after_10000_finished(ctx, monkeypatch):
    sample = Batch(id="bat_history", place_key="internal", event_ids=[], opened_at=now(), status="done")
    add_finished_history(ctx.store.batches, sample)
    pending = sample.model_copy(update={"id": "bat_pending", "status": "closed", "closed_at": now()})
    ctx.store.batches.put(pending)
    seen = []
    async def process(batch):
        seen.append(batch.id)
        ctx.stopping.set()
    monkeypatch.setattr(ctx.switchboard, "process", process)
    await asyncio.wait_for(worker(ctx), .5)
    assert seen == [pending.id]


async def test_core_keeps_polling_the_loop_while_batch_commit_is_delayed(ctx, monkeypatch):
    raw = RawEvent(dedup_key="sim_qq:delayed-commit", occurred_at=ctx.now(), seen_from="assistant",
        from_self=False, place=Place(id="project-group", kind="group", title="项目群"),
        sender=Sender(account="junior-qq", display_name="学弟"), content=[Content(type="text", text="进展")])
    event, = await ctx.inbox.accept("sim_qq", [raw])
    assert ctx.store.batches.require(event.bat_id).status == "open"
    ctx.clock_offset_s += ctx.config.current.routing.rhythm.window_s + 1

    loop = asyncio.get_running_loop()
    committing = asyncio.Event()
    release = threading.Event()
    processed = []

    def install_trace(store):
        def trace(sql):
            if sql == "COMMIT":
                loop.call_soon_threadsafe(committing.set)
                release.wait(3)

        store.db.set_trace_callback(trace)

    async def process(batch):
        if batch.id == event.bat_id:
            processed.append(batch)
            ctx.stopping.set()

    await ctx.store.run_write(install_trace)
    monkeypatch.setattr(ctx.switchboard, "process", process)
    task = asyncio.create_task(worker(ctx))
    try:
        await asyncio.wait_for(committing.wait(), 2)
        assert ctx.store.batches.require(event.bat_id).status == "open"
        assert not processed
        assert len(ctx.store.journal.list(trace_id=event.bat_id, module="B5")) == 1
        release.set()
        await asyncio.wait_for(task, 2)
    finally:
        release.set()
        ctx.stopping.set()
        await task

    batch, = processed
    assert batch.id == event.bat_id and batch.status == "closed"
    closed = ctx.store.journal.list(trace_id=event.bat_id, module="B5")[-1]
    assert closed.summary == "批次关闭" and closed.detail["event_count"] == 1


async def test_waiting_judge_backlog_backs_off_without_spawning_place_tasks(ctx, monkeypatch):
    from hypo_agent.switchboard.tests.helpers import accept

    first = await accept(ctx, kind="direct")
    for i in range(60):
        batch = first.model_copy(update={"id": f"bat_wait_{i}", "place_key": f"sim_qq:group_{i % 13}",
                                         "status": "waiting_judge"})
        ctx.store.batches.put(batch)
        save(ctx, f"retry:{batch.id}", ctx.now().timestamp() + 30)
    ctx.store.batches.put(first.model_copy(update={"status": "done"}))
    scans = []
    original = ctx.store.batches.list

    def scan(**kwargs):
        scans.append(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(ctx.store.batches, "list", scan)
    task = asyncio.create_task(worker(ctx))
    try:
        await asyncio.sleep(.18)
    finally:
        ctx.stopping.set()
        await asyncio.wait_for(task, .5)
    assert not ctx.switchboard.tasks
    assert len(scans) == 2
    await ctx.switchboard.process(batch)
    assert not ctx.switchboard.tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("monitor", [False, True])
async def test_runtime_finds_queued_delivery_after_10000_finished(ctx, monkeypatch, monitor):
    node = ctx.nodes.director()
    sample = Delivery(id="dlv_history", trace_id="bat_history", node_id=node.id,
                      events=[], expect="note", status="finished")
    add_finished_history(ctx.store.deliveries, sample)
    pending = sample.model_copy(update={"id": "dlv_pending", "status": "queued"})
    ctx.store.deliveries.put(pending)
    seen = []
    async def execute(delivery):
        seen.append(delivery.id)
        delivery.status = "finished"
        ctx.store.deliveries.put(delivery)
    monkeypatch.setattr(ctx.runtime, "_execute", execute)
    monkeypatch.setattr(ctx.runtime, "_batch_done", lambda trace_id: None)
    if monitor:
        await ctx.runtime.run_once()
        await asyncio.gather(*ctx.runtime.workers.values())
    else:
        await ctx.runtime._worker(node.id)
    assert seen == [pending.id]


@pytest.mark.asyncio
async def test_runtime_rechecks_routed_batches_beyond_old_delivery_history(ctx, monkeypatch):
    node = ctx.nodes.director()
    sample = Delivery(id="dlv_history", trace_id="bat_history", node_id=node.id,
                      events=[], expect="note", status="finished")
    add_finished_history(ctx.store.deliveries, sample)
    batch = Batch(id="bat_routed", place_key="internal", event_ids=[], opened_at=now(), status="routed")
    ctx.store.batches.put(batch)
    ctx.store.deliveries.put(sample.model_copy(update={"id": "dlv_recent", "trace_id": batch.id}))
    seen = []
    monkeypatch.setattr(ctx.runtime, "_batch_done", seen.append)
    await ctx.runtime.run_once()
    assert batch.id in seen


@pytest.mark.asyncio
async def test_outbound_finds_approved_send_after_10000_sent(ctx, monkeypatch):
    sample = SendRequest(id="snd_history", trace_id="system", from_node="core", kind="say",
        target=PlaceTarget(place="console:owner"), content=[], content_hash="history", status="sent")
    add_finished_history(ctx.store.sends, sample)
    pending = sample.model_copy(update={"id": "snd_pending", "status": "approved"})
    ctx.store.sends.put(pending)
    seen = []
    async def send(request):
        seen.append(request.id)
        return request
    monkeypatch.setattr(ctx.outbound, "send", send)
    await ctx.outbound.reconcile()
    assert seen == [pending.id]
