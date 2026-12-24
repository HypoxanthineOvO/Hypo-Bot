"""核心的可靠发送出口。业务模块只通过 Context 调用本模块。"""
import asyncio
from weakref import WeakValueDictionary
from hypo_agent.schema import AgentError, Delivery, Error, GateVerdict, PlaceTarget
from .degraded import reconcile_degraded
from .engine import SendEngine, UNKNOWN_QUERY_TIMEOUT
from .routing import channel_for, destinations

# 查询或重放后已有定论的状态；unknown/sending 仍待下一轮恢复，不通知。
RECOVERED_RESULTS = ("sent", "failed", "dry_run")
LEGACY_UNCHECKED_REASON = "直接放行发送（已关闭发前请示）"


def legacy_unchecked(request):
    verdict = request.verdict
    return bool(verdict and verdict.decision == "allow" and verdict.decided_by == "rules"
        and (verdict.reason == LEGACY_UNCHECKED_REASON
             or verdict.reason.startswith(LEGACY_UNCHECKED_REASON + "；含早先读过的")))


class Outbound(SendEngine):
    def __init__(self, ctx):
        self.ctx, self.locks = ctx, WeakValueDictionary()
        self.route_locks = WeakValueDictionary()
        self.target_locks = WeakValueDictionary()
        self.task = None

    async def send(self, request):
        try:
            return await self._send(request)
        finally:
            await self.ctx.behavior.drain_sent()

    async def _send(self, request):
        lock = self.locks.setdefault(request.id, asyncio.Lock())
        async with lock:
            stored = self.ctx.store.sends.get(request.id)
            if stored:
                if stored.target != request.target or stored.content != request.content:
                    raise AgentError("duplicate", "同一发送编号的内容不一致")
                request = stored
            if request.status not in ("approved", "sending", "unknown"):
                return request
            if self.ctx.stickers.is_inline_child(request):
                # Only orphaned best-effort attempts reach recovery. Never insert them into a later turn.
                return await self.failed(request, Error(code="unavailable", message="自动表情未确认，跳过重发"))
            unchecked = legacy_unchecked(request)
            if unchecked and request.status == "approved":
                return self.block_unchecked(request)
            route = self.ctx.store.get_send_route(request.id)
            if request.status in ("sending", "unknown"):
                if request.status == "sending":
                    request.status = "unknown"
                    self.record(request, "上次发送未留下结果，转为查询恢复", phase="recover", outcome="failed")
                if route is None:
                    if isinstance(request.target, PlaceTarget):
                        route = request.target.place
                    else:
                        request.last_error = Error(code="unavailable", message="缺少原发送场所，不能安全重发")
                        if self.is_ack(request):
                            return await self.failed(request, request.last_error)
                        return self.record(request, "原发送场所不明确，未自动重发", phase="recover", outcome="failed")
                if unchecked and channel_for(self.ctx, route)[2] is None:
                    return request  # 旧记录无法核实，不改路由、不重发。
                if not await self.query(request, route):
                    return await self.notify_recovered(request)
                if unchecked:
                    return self.block_unchecked(request)
                return await self.notify_recovered(await self.drive(request, [route], replay=True))
            try:
                routes = destinations(self.ctx, request)
            except AgentError as exc:
                return await self.failed(request, exc.error)
            return await self.drive(request, routes)

    def block_unchecked(self, request):
        request.status = "blocked"
        request.verdict = GateVerdict(decision="block", reason="旧版未校验接收权限，不再发送")
        return self.record(request, request.verdict.reason, phase="recover", outcome="blocked")

    async def notify_recovered(self, request):
        """按 snd_id 查询回收的结果补一条 note 给原节点；固定编号保证同一条结果只通知一次。"""
        if (not self.ctx.config.current.runtime.notify_recovered_sends
                or request.from_node == "core" or request.status not in RECOVERED_RESULTS
                or (request.last_error and request.last_error.message == UNKNOWN_QUERY_TIMEOUT)
                or (request.last_error and request.last_error.code == "duplicate")
                or not self.ctx.store.nodes.get(request.from_node)):
            return request
        sent = request.status == "sent"
        source = self.ctx.store.deliveries.get(request.dlv_id) if request.dlv_id else None
        note = Delivery(id="dlv_send_recovered_" + request.id, trace_id=request.trace_id,
            node_id=request.from_node, events=[], expect="note",
            origin_dlv_id=source.id if source else None,
            person=source.person if source else None,
            reply_place=source.reply_place if source else None,
            facts={"type": "send_recovered", "snd_id": request.id,
                   "result": "sent" if sent else "not_sent", "status": request.status,
                   "message": "恢复核对后：这条发送实际已发出，不要重发。" if sent
                              else "恢复核对后：这条发送实际未发出。"})
        if not self.ctx.store.deliveries.get(note.id):
            await self.ctx.runtime.deliver(note)
        return request

    async def reconcile(self, *, respect_backoff: bool = False):
        for request in self.ctx.store.sends.list(status_in=("approved", "sending", "unknown"), limit=None):
            if request.status not in ("approved", "sending", "unknown"):
                continue
            lock = self.locks.get(request.id)
            if lock and lock.locked():
                continue
            if respect_backoff and request.status == "unknown" and self.query_deferred(request):
                continue
            await self.send(request)

    async def reconcile_degraded(self, *, respect_backoff: bool = True):
        result = await reconcile_degraded(self, respect_backoff=respect_backoff)
        await self.ctx.behavior.drain_sent()
        return result

    async def start(self):
        self.task = asyncio.create_task(self.recovery_loop())

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        await self.ctx.stickers.stop_auto()

    async def recovery_loop(self):
        while not self.ctx.stopping.is_set():
            try:
                await self.reconcile(respect_backoff=True)
                await self.reconcile_degraded(respect_backoff=True)
                self.ctx.stickers.resume_auto()
            except Exception:
                self.ctx.log("system", "A4", "error", "发送恢复暂时未完成，稍后重查", outcome="failed")
            interval = max(.1, self.ctx.config.current.runtime.retry_interval_s)
            try:
                await asyncio.wait_for(self.ctx.stopping.wait(), timeout=interval)
            except TimeoutError:
                pass


def build(ctx):
    return Outbound(ctx)
