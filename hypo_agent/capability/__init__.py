"""能力调用：核心先提交意图，执行后再提交结果。"""
import asyncio
from collections import defaultdict
import jsonschema
from hypo_agent.schema import AgentError
from hypo_agent.fakes import FixtureTransport
from .transports import HttpTransport, McpTransport
from .lifecycle import Lifecycle
from .details import capability_detail
from .backend import add_call_labels, pin_backend


class Capabilities(Lifecycle):
    def __init__(self, ctx):
        self.ctx = ctx
        self.transport = FixtureTransport(ctx.config.current.runtime.fixtures_dir, ctx.store.path)
        self.transports = {"fixture": self.transport, "http": HttpTransport(ctx.http, ctx.http_for),
                           "mcp": McpTransport(ctx.http, ctx.http_for)}
        self._locks = defaultdict(asyncio.Lock)
        self._check_locks = defaultdict(asyncio.Lock)

    def list(self, query=""):
        return [c for c in self.ctx.config.current.capabilities.capabilities
                if query.casefold() in (c.id + c.title + c.description).casefold()]

    def capability(self, capability_id):
        cap = next((c for c in self.list() if c.id == capability_id), None)
        if not cap:
            raise AgentError("not_found", "这项能力没有登记")
        return cap

    def record(self, call, summary, outcome="ok", **detail_args):
        return self.ctx.entry(call.trace_id, "X1", "capability", summary, outcome=outcome,
            refs={"cap_id": call.id, "node_id": call.from_node},
            detail=capability_detail(self.ctx, call, **detail_args))

    def save(self, call, summary, outcome="ok"):
        self.ctx.store.cap_calls.put(call, self.record(call, summary, outcome))
        return call

    def needs_gate(self, call):
        if call.status == "received":
            return True
        if call.status != "waiting_ask":
            return False
        linked = self.ctx.store.db.execute("SELECT 1 FROM asks WHERE "
            "json_extract(data,'$.blocks.cap_id')=? LIMIT 1", (call.id,)).fetchone()
        return linked is None

    async def call(self, call):
        async with self._locks[call.id]:
            old = self.ctx.store.cap_calls.get(call.id)
            if old:
                fields = ("capability_id", "args", "from_node", "dlv_id", "trace_id")
                if any(getattr(old, key) != getattr(call, key) for key in fields):
                    raise AgentError("duplicate", "同一能力调用编号的内容不一致")
                if not self.needs_gate(old):
                    self.ctx.store.journal.put(self.record(old, "重复请求，返回已有结果", "skipped"))
                    return old
                call = old
            cap = self.pending_capability(call) if old else self.capability(call.capability_id)
            if cap is None:
                return call
            try:
                args_for_schema = call.args
                if (call.capability_id == "mail.send" and isinstance(call.args, dict)
                        and isinstance(call.args.get("attachments"), list)
                        and all(isinstance(item, dict)
                                and set(item) == {"path", "name", "mime", "size", "sha256"}
                                for item in call.args["attachments"])):
                    args_for_schema = {k: v for k, v in call.args.items() if k != "attachments"}
                jsonschema.validate(args_for_schema, cap.input_schema)
            except (jsonschema.ValidationError, jsonschema.SchemaError):
                raise AgentError("invalid_request", "能力参数不符合登记的格式") from None
            call = call.model_copy(deep=True)
            add_call_labels(call, cap)
            call.status, call.result, call.last_error = "received", None, None
            with self.ctx.store.transaction():
                pin_backend(self.ctx, call, cap)
                self.save(call, "能力调用已登记，准备出口检查")
        return await self.advance_received(call.id)

    async def advance_received(self, cap_id):
        async with self._check_locks[cap_id]:
            async with self._locks[cap_id]:
                call = self.ctx.store.cap_calls.require(cap_id)
                if not self.needs_gate(call):
                    return call
                cap = self.pending_capability(call)
                if cap is None:
                    return call
            # 通知可能等待外部 HTTP，不能持有执行锁阻塞本人答复。
            checked = await self.ctx.gate.check_capability(call, cap)
            async with self._locks[cap_id]:
                current = self.ctx.store.cap_calls.require(cap_id)
                call = checked if current.status == "received" else current
                if call.status in ("waiting_ask", "denied", "ok"):
                    return self.save(call, "能力调用已完成检查，按检查结果处理",
                                     "blocked" if call.status == "denied" else "ok")
                if call.status != "running":
                    raise AgentError("internal", "能力检查没有给出可执行状态")
                cap = self.pending_capability(call)
                return await self.execute(call, cap) if cap is not None else call

    async def query(self, cap_id):
        async with self._locks[cap_id]:
            call = self.ctx.store.cap_calls.get(cap_id)
            if call and call.status == "unknown":
                return await self.recover(call)
            return call

    async def resume(self, cap_id, approved):
        async with self._locks[cap_id]:
            call = self.ctx.store.cap_calls.require(cap_id)
            if call.status != "waiting_ask":
                return call
            if not approved:
                call.status = "denied"
                return self.save(call, "本人未同意，本次能力调用不执行", "blocked")
            cap = self.pending_capability(call)
            return await self.execute(call, cap) if cap is not None else call


def build(ctx):
    return Capabilities(ctx)
