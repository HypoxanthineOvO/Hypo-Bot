import asyncio
import json
import logging
import time
from hypo_agent.realtime import superseded
from hypo_agent.schema import AgentError
from hypo_agent.voice_turn import save_batch_result
from .commentary_hook import cancel_delayed_ack, stop_delayed_acks
from .wechat_typing import typing_turn
from .journal import DeliveryQueue, delivery_entry, pending_nodes, queue_delivery

log = logging.getLogger("hypo_agent.runtime")
IDLE_POLL_INTERVAL_S = 10.0


async def deliver(self, delivery):
    saved = self.ctx.store.deliveries.get(delivery.id)
    if saved:
        fields = {"status", "attempts", "submitted_at", "finished_at", "last_error", "context"}
        if saved.model_dump(exclude=fields) != delivery.model_dump(exclude=fields):
            raise AgentError("duplicate", "同一派送编号的内容不一致")
        if saved.status not in ("queued", "submitted"):
            return saved
        delivery = saved
        if delivery.status == "queued" and not self.ctx.store.db.execute(
                "SELECT 1 FROM meta WHERE key=?", (f"runtime_queue:{delivery.id}",)).fetchone():
            with self.ctx.store.transaction():
                queue_delivery(self.ctx, delivery)
    else:
        delivery.status = "queued"
        with self.ctx.store.transaction():
            queue_delivery(self.ctx, delivery)
            self.ctx.store.deliveries.put(delivery, delivery_entry(self.ctx, delivery, "派送已排队"))
    if superseded(self.ctx, delivery.trace_id):
        self.wake_superseded()
        return delivery
    if (delivery.facts or {}).get("lightweight_reply"):
        start_lightweight(self, delivery)
        return delivery
    if delivery.node_id not in self.workers or self.workers[delivery.node_id].done():
        self.workers[delivery.node_id] = asyncio.create_task(self._worker(delivery.node_id))
    return delivery


def start_lightweight(self, delivery):
    """轻量问候不排节点串行队列，单独并发跑完；发送仍经 outbox.send 与 Gate。"""
    tasks = self.lightweight
    task = tasks.get(delivery.id)
    if task is None or task.done():
        tasks[delivery.id] = task = asyncio.create_task(_run_lightweight(self, delivery))
        task.add_done_callback(lambda done, dlv_id=delivery.id: tasks.pop(dlv_id, None)
                               if tasks.get(dlv_id) is done else None)
    return task


async def _run_lightweight(self, delivery):
    try:
        with typing_turn(self, delivery):
            await self._execute_lightweight(delivery)
    except (AgentError, ConnectionError) as exc:
        if isinstance(exc, AgentError) and not exc.error.retryable:
            await self._failed(delivery, exc.error)


async def _worker(self, node_id):
    queue = DeliveryQueue(self.ctx, node_id)
    while delivery := queue.take():
        try:
            if superseded(self.ctx, delivery.trace_id):
                self.wake_superseded()
                break
            if (delivery.facts or {}).get("lightweight_reply"):
                await start_lightweight(self, delivery)
            else:
                with typing_turn(self, delivery):
                    await self._execute(delivery)
        except (AgentError, ConnectionError) as exc:
            # 底座不可用时保留待处理派送，等下一轮重试。
            if isinstance(exc, AgentError) and not exc.error.retryable:
                await self._failed(delivery, exc.error)
                continue
            break


async def run_once(self, *, poll_idle: bool | None = None):
    if poll_idle is None:
        poll_idle = getattr(self, "_monitor_poll_idle", True)
    self.wake_superseded()
    await self._resume_closures()
    await self._resume_fences()
    nodes = pending_nodes(self.ctx)
    for node_id in nodes:
        if node_id not in self.workers or self.workers[node_id].done():
            self.workers[node_id] = asyncio.create_task(self._worker(node_id))
    if poll_idle:
        idle_timeout = max(2.0, self.ctx.config.current.runtime.retry_interval_s)
        slots = asyncio.Semaphore(8)

        async def consume_idle(node):
            async with slots:
                task = self.workers.get(node.id)
                if task and not task.done():
                    return
                try:
                    async with asyncio.timeout(idle_timeout):
                        await self._consume(node.session_ref, node.id)
                except (TimeoutError, ConnectionError, AgentError):
                    pass

        await asyncio.gather(*(consume_idle(node) for node in self.ctx.store.nodes.list(limit=None)
                               if node.id not in nodes and node.session_ref))
        # Completion events normally settle their own batch. The idle sweep
        # repairs missed notifications without hydrating every pending batch.
        ready = self.ctx.store.db.execute("""
            SELECT b.id FROM batches b WHERE json_extract(b.data,'$.status') = 'routed'
            AND EXISTS (SELECT 1 FROM deliveries d WHERE json_extract(d.data,'$.trace_id') = +b.id)
            AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE json_extract(d.data,'$.trace_id') = +b.id
                            AND json_extract(d.data,'$.status') IN ('queued','submitted'))
            AND NOT EXISTS (
                SELECT 1 FROM asks a LEFT JOIN meta done ON done.key = 'gate:ask_done:' || a.id
                WHERE json_extract(a.data,'$.trace_id') = +b.id AND json_extract(a.data,'$.blocks') IS NOT NULL
                  AND (json_extract(a.data,'$.status') = 'open' OR done.value IS NOT 'true'))
            """).fetchall()
        for (trace_id,) in ready:
            await self.settle_batch(trace_id)


async def start(self):
    await self.backend.start()
    if getattr(self, "worker_manager", None) is not None:
        self.worker_manager.reconcile_orphaned_tasks()
    async def monitor():
        last_idle_poll = float("-inf")
        while True:
            due = (time.monotonic() - last_idle_poll) >= IDLE_POLL_INTERVAL_S
            self._monitor_poll_idle = due
            try:
                await self.run_once()
                if due:
                    last_idle_poll = time.monotonic()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("运行监控一轮异常，下一轮重试：%s", type(exc).__name__)
            finally:
                self._monitor_poll_idle = True
            await asyncio.sleep(max(.01, self.ctx.config.current.runtime.retry_interval_s))
    self.monitor = asyncio.create_task(monitor())


async def stop(self):
    tasks = [t for t in [self.monitor, self.supersession_task, *self.workers.values(), *self.lightweight.values()]
             if t is not None]
    for task in tasks:
        task.cancel()
    await stop_delayed_acks(self.ctx)
    await asyncio.gather(*tasks, return_exceptions=True)
    if getattr(self, "worker_manager", None) is not None:
        await self.worker_manager.stop()
    await self.backend.stop()


def _finish(self, delivery):
    failed = delivery.status == "failed"
    self.ctx.store.deliveries.put(delivery, delivery_entry(self.ctx, delivery,
        "派送处理失败" if failed else "派送处理完成", outcome="failed" if failed else "ok"))
    cancel_delayed_ack(self.ctx, delivery.trace_id)


def ask_pending(ctx, ask):
    if not ask.blocks:
        return False
    if ask.status == "open":
        return True
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (f"gate:ask_done:{ask.id}",)).fetchone()
    try:
        return not row or json.loads(row[0]) is not True
    except (ValueError, TypeError):
        return True


async def settle_batch(self, trace_id):
    return self._batch_done(trace_id)


def _batch_done(self, trace_id):
    with self.ctx.store.transaction():
        batch = self.ctx.store.batches.get(trace_id)
        if not batch or batch.status not in ("routed", "done", "failed") or superseded(self.ctx, trace_id):
            return batch
        deliveries = self.ctx.store.deliveries.list(trace_id=trace_id, limit=None)
        if not deliveries:
            return batch  # record_only 由总机直接完成。
        pending = any(d.status in ("queued", "submitted") for d in deliveries)
        blocked = any(ask_pending(self.ctx, ask) for ask in self.ctx.store.asks.list(
            trace_id=trace_id, limit=None))
        status = "routed" if pending or blocked else (
            "done" if all(d.status == "finished" for d in deliveries) else "failed")
        if batch.status != status:
            batch.status = status
            if status != "routed":
                batch.stage = "D4"
            save_batch_result(self.ctx, batch)
        return batch
