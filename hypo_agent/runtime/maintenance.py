"""在派送隔离锁保护下重建空闲节点会话。"""
import asyncio
from datetime import datetime
import logging


log = logging.getLogger("hypo_agent.runtime")


def _is_busy(self, node_id: str) -> bool:
    store = self.ctx.store
    pending = store.deliveries.list(node_id=node_id, status_in=("queued", "submitted"), limit=1)
    worker = self.workers.get(node_id)
    if pending or (worker is not None and not worker.done()):
        return True
    for task_id, run in self.worker_manager.active.items():
        if not run.done():
            task = store.tasks.get(task_id)
            if task and task.owner_node == node_id:
                return True
    return False


async def rotate_idle_sessions(
    self, *, now: datetime | None = None, nightly: bool = True, context_limit: float | None = None,
) -> dict[str, list[str]]:
    ctx = self.ctx
    day = (now or ctx.now()).astimezone(ctx.timezone()).date().isoformat() if nightly else None
    rotated, skipped_busy, failed = [], [], []
    for node in ctx.store.nodes.list(limit=None):
        old_ref = node.session_ref
        if not old_ref:
            continue
        try:
            if _is_busy(self, node.id):
                skipped_busy.append(node.id)
                continue
            async with self.isolation_locks.setdefault(node.id, asyncio.Lock()):
                marker = f"pi_nightly_rebuild:{node.id}"
                last_nightly = None
                nightly_due = False
                if day is not None:
                    last_nightly = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (marker,)).fetchone()
                    nightly_due = not last_nightly or last_nightly[0] < day
                if not nightly_due and context_limit is None:
                    continue
                current = ctx.store.nodes.get(node.id)
                if not current or current.session_ref != old_ref:
                    continue
                # 等待隔离锁和查询底座期间，都可能有新派送入队。
                if _is_busy(self, node.id):
                    skipped_busy.append(node.id)
                    continue
                if context_limit is not None:
                    detail = await self.backend.status_detail(old_ref)
                    status = detail["status"]
                    usage = detail.get("context_usage") or {}
                else:
                    status = await self.status(old_ref)
                    usage = {}
                if status == "busy" or _is_busy(self, node.id):
                    skipped_busy.append(node.id)
                    continue
                ratio = usage.get("ratio")
                context_due = (status == "idle" and context_limit is not None
                               and isinstance(ratio, (int, float)) and not isinstance(ratio, bool)
                               and ratio >= context_limit)
                current = ctx.store.nodes.get(node.id)
                if not current or current.session_ref != old_ref:
                    continue
                # 重建前按上海日期占位，进程中断后也不会重跑已开始的计划轮换。
                claimed = nightly_due and ctx.store.db.execute(
                    "INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value "
                    "WHERE meta.value < excluded.value", (marker, day),
                ).rowcount == 1
                if not claimed and not context_due:
                    continue
                try:
                    new_ref = await self.rebuild(current, ctx.nodes.bootstrap(current))
                    if not new_ref or new_ref == old_ref:
                        raise RuntimeError("还没有得到独立的新会话")
                except Exception:
                    if claimed and last_nightly:
                        ctx.store.db.execute("UPDATE meta SET value=? WHERE key=? AND value=?",
                                             (last_nightly[0], marker, day))
                    elif claimed:
                        ctx.store.db.execute("DELETE FROM meta WHERE key=? AND value=?", (marker, day))
                    raise
                if claimed:
                    ctx.log("system", "D4", "accept", "夜间空闲会话已卸载重建", refs={"node_id": node.id},
                            detail={"reason": "nightly", "old_ref": old_ref, "new_ref": new_ref})
                if context_due:
                    ctx.log("system", "G1", "accept", "已自动轮换重建 Pi 节点会话",
                            detail={"node_id": node.id, "reason": "context_ratio",
                                    "new_ref": new_ref, "context_usage": usage})
                rotated.append(node.id)
        except Exception as exc:
            log.warning("空闲会话重建失败，节点 %s：%s", node.id, type(exc).__name__)
            failed.append(node.id)
    return {"rotated": rotated, "skipped_busy": skipped_busy, "failed": failed}
