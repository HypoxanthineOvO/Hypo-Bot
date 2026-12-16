"""终止后先隔离旧会话，再允许本节点的下个派送提交。"""
import asyncio
from weakref import WeakValueDictionary
import json
from hypo_agent.realtime import REPLACED_REASON, TAKEN_OVER, superseded
from hypo_agent.schema import AgentError, Error
from .journal import log_delivery


def fence_key(node_id):
    return f"runtime_fence:{node_id}"


def save_fence(ctx, node, delivery, status, error):
    fence = {"session_ref": node.session_ref, "dlv_id": delivery.id,
             "status": status, "error": error.model_dump()}
    ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (fence_key(node.id), json.dumps(fence)))


async def cancel(self, session_ref, dlv_id, *, reschedule=True):
    delivery = self.ctx.store.deliveries.get(dlv_id)
    node = self.ctx.store.nodes.get(delivery.node_id) if delivery else None
    if not delivery or delivery.status not in ("queued", "submitted") or not node or node.session_ref != session_ref:
        return await self.backend.cancel(session_ref, dlv_id)
    error = Error(code="forbidden", message=REPLACED_REASON if superseded(self.ctx, delivery.trace_id) else "这次派送已取消")
    if delivery.status == "submitted":
        save_fence(self.ctx, node, delivery, "cancelled", error)
    worker = self.workers.get(node.id)
    if delivery.status == "submitted" and worker and worker is not asyncio.current_task() and not worker.done():
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    result = await self._terminate(delivery, "cancelled", error)
    if reschedule:
        await self.run_once()
    return result


async def _isolate(self, node):
    if not isinstance(self.isolation_locks, WeakValueDictionary):
        self.isolation_locks = WeakValueDictionary(self.isolation_locks)
    lock = self.isolation_locks.setdefault(node.id, asyncio.Lock())
    async with lock:
        key = fence_key(node.id)
        row = self.ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if not row:
            return
        fence = json.loads(row[0])
        pending = self.ctx.store.deliveries.get(fence["dlv_id"])
        if not pending or pending.status not in ("queued", "submitted"):
            old_ref = fence["session_ref"]
            node = self.ctx.store.nodes.require(node.id)
            if not node.session_ref or node.session_ref == old_ref:
                old_node = node.model_copy(update={"session_ref": old_ref})
                try:
                    bootstrap = self.ctx.nodes.bootstrap(old_node)
                    new_ref = (await self._rebuild_delivery(old_node, bootstrap, pending) if pending
                               else await self.rebuild(old_node, bootstrap))
                    if not new_ref or new_ref == old_ref:
                        raise AgentError("unavailable", "还没有得到独立的新会话", True)
                except Exception as exc:
                    raise AgentError("unavailable", "旧会话还没隔离，后续派送继续排队", True) from exc
            self.ctx.store.db.execute("DELETE FROM meta WHERE key=?", (key,))
            return
    # 终止会再次进入隔离，不能持有隔离锁等待它。
    await self._terminate(pending, fence["status"], Error.model_validate(fence["error"]))
    await self._isolate(node)



async def _close_asks(self, dlv_id, reason):
    try:
        await self.ctx.gate.close_delivery_asks(dlv_id, reason)
    except Exception:
        delivery = self.ctx.store.deliveries.get(dlv_id)
        if delivery:
            log_delivery(self.ctx, delivery, "相关请示的关闭还待重试", outcome="failed")
        else:
            self.ctx.log("system", "D4", "error", "请示关闭记录找不到原派送", outcome="failed",
                         refs={"dlv_id": dlv_id})
        return
    self.ctx.store.db.execute("DELETE FROM meta WHERE key=?", (f"runtime_close:{dlv_id}",))


async def _terminate(self, delivery, status, error):
    if not isinstance(self.end_locks, WeakValueDictionary):
        self.end_locks = WeakValueDictionary(self.end_locks)
    lock = self.end_locks.setdefault(delivery.id, asyncio.Lock())
    async with lock:
        delivery = self.ctx.store.deliveries.require(delivery.id)
        if delivery.status not in ("queued", "submitted"):
            return "not_running"
        return await end_once(self, delivery, status, error)


async def end_once(self, delivery, status, error):
    from .processing import failure_note
    ctx = self.ctx
    node = ctx.store.nodes.get(delivery.node_id)
    result = "not_running"
    if delivery.status == "submitted" and node and node.session_ref:
        save_fence(ctx, node, delivery, status, error)
        try:
            async with asyncio.timeout(max(.1, min(5, ctx.config.current.runtime.delivery_timeout_s))):
                result = await self.backend.cancel(node.session_ref, delivery.id)
        except Exception:
            result = "unsupported"
        if result not in ("cancelled", "not_running", "unsupported"):
            result = "unsupported"
    with ctx.store.transaction():
        delivery.status, delivery.finished_at, delivery.last_error = status, ctx.now(), error
        ctx.store.deliveries.put(delivery)
        if result in ("cancelled", "not_running"):
            ctx.store.db.execute("DELETE FROM meta WHERE key=? AND json_extract(value, '$.dlv_id')=?",
                                 (fence_key(delivery.node_id), delivery.id))
        ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",
            (f"runtime_close:{delivery.id}", error.message))
        note = failure_note(ctx, delivery) if status == "failed" and not delivery.optional_chime_in else None
        if note and not ctx.store.deliveries.get(note.id):
            ctx.store.deliveries.put(note)
        replaced = superseded(ctx, delivery.trace_id)
        log_delivery(ctx, delivery, REPLACED_REASON if replaced else "主动插话执行失败"
                     if status == "failed" and delivery.optional_chime_in else
                     "派送失败，交主任处理" if status == "failed" else "这次派送已取消",
                     outcome="skipped" if replaced else "failed")
        if replaced:
            from .commentary_hook import cancel_delayed_ack
            cancel_delayed_ack(ctx, delivery.trace_id)
    await self._close_asks(delivery.id, error.message)
    if node:
        try:
            await self._isolate(node)
        except AgentError:
            log_delivery(ctx, delivery, "旧会话还没隔离，后续派送继续排队", outcome="failed")
    if status == "failed" and not delivery.optional_chime_in:
        await self._notify(delivery)
    await self.settle_batch(delivery.trace_id)
    return result


async def _resume_closures(self):
    rows = self.ctx.store.db.execute("SELECT key,value FROM meta WHERE key GLOB 'runtime_close:*'").fetchall()
    for key, reason in rows:
        await self._close_asks(key.split(":", 1)[1], reason)


async def _resume_fences(self):
    rows = self.ctx.store.db.execute("SELECT key FROM meta WHERE key GLOB 'runtime_fence:*'").fetchall()
    for (key,) in rows:
        node = self.ctx.store.nodes.get(key.split(":", 1)[1])
        worker = self.workers.get(node.id) if node else None
        if node and (worker is None or worker.done()):
            try:
                await self._isolate(node)
            except AgentError:
                pass


def wake_superseded(self):
    if self.supersession_task is None or self.supersession_task.done():
        rows = self.ctx.store.db.execute("""
            SELECT d.id, json_extract(d.data, '$.node_id') FROM deliveries d
            JOIN meta m ON m.key = ? || json_extract(d.data, '$.trace_id')
            WHERE json_extract(d.data, '$.status') IN ('queued', 'submitted')
            """, (TAKEN_OVER,)).fetchall()
        if rows:
            self.supersession_task = asyncio.create_task(self.retire_superseded(rows))


async def retire_superseded(self, rows):
    for dlv_id, node_id in rows:
        delivery = self.ctx.store.deliveries.require(dlv_id)
        if delivery.status not in ("queued", "submitted"):
            continue
        node = self.ctx.store.nodes.get(node_id)
        if node and node.session_ref:
            await self.cancel(node.session_ref, dlv_id, reschedule=False)
        else:
            await self._terminate(delivery, "cancelled", Error(code="forbidden", message=REPLACED_REASON))
        worker = self.workers.get(node_id)
        if worker is None or worker.done():
            self.workers[node_id] = asyncio.create_task(self._worker(node_id))
