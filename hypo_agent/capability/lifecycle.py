"""结果不明的调用先查询；不能确认的交主任，不盲目重做。"""
import asyncio
import jsonschema
from hypo_agent.schema import AgentError, Error
from .files import register_files
from .backend import add_call_labels, pin_backend, same_backend
from .transports import status_result


class Lifecycle:
    def pending_capability(self, call):
        try:
            cap = self.capability(call.capability_id)
        except AgentError:
            cap = None
        if cap is not None and same_backend(self.ctx, call, cap):
            return cap
        call.status, call.result = "failed", None
        call.last_error = Error(code="unavailable", message="能力后端已变更或无法确认，不继续原调用")
        self.save(call, call.last_error.message, "failed")
        return None

    async def execute(self, call, cap):
        add_call_labels(call, cap)
        call.status, call.last_error = "running", None
        with self.ctx.store.transaction():
            pin_backend(self.ctx, call, cap)
            self.save(call, f"准备调用：{cap.title}")
        try:
            result = await self.transports[cap.transport.type].call(cap, call.id, call.args)
            jsonschema.validate(result, cap.output_schema)
            with self.ctx.store.transaction():
                call.result = register_files(self.ctx, call, result)
                call.status = "ok"
                self.save(call, f"{cap.title}已完成")
        except asyncio.CancelledError:
            # 意图已提交，交给下一次启动查询，不在取消路径重试。
            raise
        except AgentError as exc:
            if exc.error.code in ("invalid_request", "forbidden", "not_found"):
                call.status = "failed"
                call.last_error = exc.error
                self.save(call, f"能力调用未通过：{exc.error.message}", "failed")
                return call
            call.status = "unknown" if cap.effect in ("write", "act") else "failed"
            call.last_error = Error(code="unavailable", message="能力服务未返回可确认的结果")
            self.save(call, "能力调用结果不明" if call.status == "unknown" else "能力读取失败", "failed")
            if call.status == "unknown":
                await self.attention(call)
        except Exception:
            call.status = "unknown" if cap.effect in ("write", "act") else "failed"
            call.last_error = Error(code="unavailable", message="能力服务未返回可确认的结果")
            self.save(call, "能力调用结果不明" if call.status == "unknown" else "能力读取失败", "failed")
            if call.status == "unknown":
                await self.attention(call)
        return call

    async def start(self):
        for call in self.ctx.store.cap_calls.list(status="running", limit=None):
            call.status = "unknown"
            call.last_error = Error(code="unavailable", message="核心重启，需核实上次能力调用的结果")
            self.save(call, "核心重启，上次能力调用结果尚未确认", "failed")
        for call in self.ctx.store.cap_calls.list(status="unknown", limit=None):
            async with self._locks[call.id]:
                await self.recover(call)
        for call in self.ctx.store.cap_calls.list(status_in=("received", "waiting_ask"), limit=None):
            if self.needs_gate(call):
                await self.call(call)

    async def recover(self, call):
        cap = self.pending_capability(call)
        if cap is None:
            return call
        add_call_labels(call, cap)
        if not cap.supports_status_query:
            await self.attention(call)
            return call
        try:
            transport = self.transports[cap.transport.type]
            if cap.transport.type == "fixture":
                result = await transport.query(call.id)
                answer = {"state": "ok", "result": result} if result is not None else {"state": "not_seen"}
            else:
                answer = status_result(await transport.query(cap, call.id))
        except Exception:
            self.save(call, "能力状态查询失败，保留结果不明状态", "failed")
            await self.attention(call)
            return call
        state = answer["state"]
        self.ctx.store.journal.put(self.record(call, "已查询上次调用的状态",
            result={"查询状态": state, "结果": answer.get("result")}))
        if state == "not_seen":
            cap = self.pending_capability(call)
            return await self.execute(call, cap) if cap is not None else call
        if state == "ok":
            try:
                with self.ctx.store.transaction():
                    jsonschema.validate(answer["result"], cap.output_schema)
                    call.result = register_files(self.ctx, call, answer["result"])
                    call.status, call.last_error = "ok", None
                    return self.save(call, "已找回上次能力调用的结果")
            except Exception:
                call.status, call.result = "unknown", None
                call.last_error = Error(code="unavailable", message="查到的能力结果无法登记，需人工核实")
                self.save(call, "查到的能力结果无法登记，暂不重新执行", "failed")
                await self.attention(call)
                return call
        if state == "failed":
            call.status = "failed"
            call.last_error = Error(code="unavailable", message="能力服务确认上次执行失败")
            return self.save(call, "能力服务确认执行失败，不重复执行", "failed")
        await self.attention(call)
        return call

    async def attention(self, call):
        key = "cap_unknown_notified:" + call.id
        if self.ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone():
            return
        dedup_key = "cap_unknown:" + call.id
        payload = {
            "to": "director", "type": "capability_unknown", "cap_id": call.id,
            "capability_id": call.capability_id,
            "message": "能力结果不明，请核实，不要换编号自动重做。",
        }
        try:
            # Reuse a pre-upgrade event if the owner notification still needs to be retried.
            existing = self.ctx.store.events.list(dedup_key=dedup_key)
            if not existing or existing[0].payload != payload:
                payload["source_dlv_id"] = call.dlv_id
            await self.ctx.inbox.internal("system", dedup_key, payload)
            await self.ctx.gate.notify_owner("info", "一项能力调用结果不明，已交主任核实，暂不重复执行。",
                                             trace_id=call.trace_id)
        except Exception:
            self.ctx.store.journal.put(self.record(call, "结果不明的通知尚未送达", "failed"))
            return
        self.ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, "true"))
