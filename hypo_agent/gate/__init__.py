"""出口：先裁决并记录，再交发送器执行。"""
import asyncio
from weakref import WeakValueDictionary
from hypo_agent.realtime import reserve_effect
from hypo_agent.schema import *
from .availability import owner_availability
from .policy import Policy
from .secrets import redact_secrets
from .asks import Asks
from .notify import NIGHT_ARCHIVE_TOPIC, NIGHT_NOTIFY_PREFIX, Notifications, is_ops_alert
from .capabilities import CapabilityChecks
from .details import Details


class Gate(Policy, Asks, Notifications, CapabilityChecks, Details):
    def __init__(self, ctx):
        self.ctx = ctx
        self.send_locks = WeakValueDictionary()
        self.delivery_locks = WeakValueDictionary()
        self.ask_locks = WeakValueDictionary()
        self.notice_locks = WeakValueDictionary()
        self.digest_lock = asyncio.Lock()
        self.retry_task = None
        self.voice_tasks = set()
        self.send_tasks = set()
        self._decisions = {}

    def owner_availability(self, now=None):
        return owner_availability(self.ctx, now)

    async def submit(self, request):
        return await self._submit_locked(request)

    async def _submit_locked(self, request, *, reserve=None):
        async with self.send_locks.setdefault(request.id, asyncio.Lock()):
            if request.dlv_id:
                async with self.delivery_locks.setdefault(request.dlv_id, asyncio.Lock()):
                    return await self._submit(request, reserve=reserve)
            return await self._submit(request, reserve=reserve)

    def _same_send_target(self, stored, request):
        if stored.target == request.target:
            return True
        # Older night notices stored the effective target instead of the original intent.
        return (stored.kind == request.kind == "notify_owner"
                and isinstance(stored.target, OwnerTarget) and stored.target.owner_tier == "info"
                and isinstance(request.target, OwnerTarget) and request.target.owner_tier == "important"
                and stored.target.topic == (request.target.topic or NIGHT_ARCHIVE_TOPIC)
                and self.meta_get(NIGHT_NOTIFY_PREFIX + stored.id) is True)

    async def approve_inline_sticker(self, request):
        # The parent holds the delivery lock while waiting for its outbound task.
        if not self.ctx.stickers.is_inline_child(request):
            raise AgentError("invalid_request", "仅允许正文附带的自动表情")
        async with self.send_locks.setdefault(request.id, asyncio.Lock()):
            return await self._submit(request, inline=True)

    async def _submit(self, request, *, reserve=None, inline=False):
        ctx = self.ctx
        old = ctx.store.sends.get(request.id)
        if old:
            intent = ("content_hash", "content", "kind", "from_node", "dlv_id",
                      "deferrable", "extra_labels", "origin_snd_id", "source_refs")
            if not self._same_send_target(old, request) or any(
                    getattr(old, field) != getattr(request, field) for field in intent):
                raise AgentError("duplicate", "同一发送编号的内容不一致")
            if (is_ops_alert(old) and old.status in ("approved", "failed")
                    and old.verdict and old.verdict.decision == "allow"):
                return await self.dispatch(old)
            orphan = old.status == "waiting_ask" and not self.blocking_ask("snd_id", old.id)
            if old.status != "received" and not orphan:
                ctx.log(old.trace_id, "E4", "gate", "重复申请", outcome="skipped",
                    refs={"snd_id": old.id}, detail=self.stored_gate_detail(old,
                        "重复申请，沿用已保存的裁决，不重新检查") or {"duplicate_of": old.id, "status": old.status})
                return old
            request = old
        if self.cancel_stale_send(request):
            return request
        if request.dlv_id:
            for old in ctx.store.sends.list(dlv_id=request.dlv_id, limit=None):
                if (old.id != request.id and old.content_hash == request.content_hash
                        and self._same_send_target(old, request)):
                    ctx.log(request.trace_id, "E4", "gate", "重复申请，沿用第一次的结果",
                        outcome="skipped", refs={"snd_id": request.id},
                        detail=self.stored_gate_detail(old, "同派送的重复申请，沿用原裁决，不重新检查")
                        or {"duplicate_of": old.id, "status": old.status})
                    return old
        if request.dlv_id:
            with ctx.store.transaction():
                if not reserve_effect(ctx, request.trace_id):
                    self.cancel_stale_send(request)
                    return request
        attached, earlier = self.collect_labels(request)
        request.verdict = await self.verdict(request, attached, earlier)
        if self.cancel_stale_send(request):
            return request
        decision = request.verdict.decision
        if ctx.stickers.is_auto(request) and decision != "allow":
            request.status = "blocked"
            self._decisions.pop(request.id, None)
            return self.save_send(request, "E4", "自动表情没有通过发送裁决", outcome="skipped")
        request.status = {"allow": "approved", "block": "blocked",
            "ask_owner": "received", "defer": "deferred"}[decision]
        notice = self.blocked_send_notice(request) if decision == "block" else None
        with ctx.store.transaction():
            if decision != "block" and reserve is not None and (reason := reserve()):
                request.status = "blocked"
                request.verdict = GateVerdict(decision="block", reason=reason)
                self._decisions.pop(request.id, None)
                return self.save_send(request, "E4", "该事项已处理，跳过重复通知", outcome="skipped")
            self.save_send(request, "E1", request.verdict.reason,
                           outcome="blocked" if decision in ("block", "ask_owner") else "ok")
            if notice:
                ctx.store.sends.put(notice)
        if decision == "ask_owner":
            await self.ask_for_send(request)
            current = ctx.store.sends.require(request.id)
            self.save_send(current, "E4", "已记录发送裁决：等待本人答复" if current.status == "waiting_ask"
                           else "已记录本人的答复处理结果",
                           outcome="blocked" if current.status == "blocked" else "ok")
            return current
        if decision == "defer":
            return self.defer(request)
        if decision == "block":
            self.save_send(request, "E4", "已记录发送裁决：拦下")
            if notice:
                await self.submit(notice)
            return request
        if inline:
            return request  # Outbound already holds the target lock and owns this single attempt.
        return await self.dispatch(request)

    def save_send(self, request, module, summary, outcome="ok"):
        with self.ctx.store.transaction():
            old = self.ctx.store.sends.get(request.id)
            if old and old.status == "deferred" and request.status != "deferred":
                item = self.ctx.store.digest.get(request.id)
                if item and not item.sent_at:
                    self.invalidate_digest(request.id)
            detail = self._decisions.pop(request.id, None) if module == "E1" else None
            if module == "E1" and detail is None and self.owner_target(request):
                detail = self.owner_gate_detail(request)
            if detail:
                self.meta_put("gate:detail:" + request.id, detail)
            if module == "E1":
                summary = {"allow": "权限检查通过", "ask_owner": "权限检查待答复",
                    "block": "权限检查拦下", "defer": "通知留到晚间"}[request.verdict.decision]
            elif module == "E2" and request.verdict:
                detail = self.stored_gate_detail(request,
                    request.verdict.reason + ("；按本人这次答复处理，不重新检查" if request.verdict.decided_by == "owner" else ""))
            elif module == "E5":
                detail = self.stored_gate_detail(request, "演习模式；实际发送没有发生")
            if detail is None:
                content = [part.model_dump(mode="json") for part in request.content]
                for part in content:
                    if part.get("text"):
                        part["text"] = redact_secrets(part["text"])
                detail = {"snd_id": request.id, "status": request.status,
                    "target": request.target.model_dump(mode="json"),
                    "content": content,
                    "origin_snd_id": request.origin_snd_id,
                    "decision": request.verdict.decision if request.verdict else None,
                    "reason": request.verdict.reason if request.verdict else None,
                    "attempts": request.attempts, "last_error": request.last_error.model_dump(mode="json") if request.last_error else None}
            return self.ctx.store.sends.put(request, self.ctx.entry(request.trace_id,
                module, "gate", summary, outcome=outcome, detail=detail,
                refs={"snd_id": request.id, "node_id": request.from_node}))

    async def check_capability(self, call, capability):
        return await self.capability_verdict(call, capability)


def build(ctx):
    gate = Gate(ctx)
    ctx.core_handlers["ask_expire"] = gate.on_expire
    ctx.core_handlers["digest"] = gate.on_digest
    return gate
