import asyncio
import hashlib
import json
from ulid import ULID
from pydantic import ValidationError
from hypo_agent.archive.guidance import PROJECTION_KINDS, read_projection
from hypo_agent.shared.provenance import _is_all_owner_delivery
from hypo_agent.realtime import READ_TOOLS, REPLACED_REASON, reserve_effect, superseded
from hypo_agent.schema import AgentError, ArchiveSearchArgs, TOOL_MODELS
from .conversation import PLACE_SUMMARY, place_summary
from .audit import audit
from .timing import call_timing
from .intent import begin_intent, recover, send_notice, recovery_summary, LOCAL_TOOLS
from .permissions import remember_result


def effect_id(key, prefix):
    return f"{prefix}_{ULID.from_bytes(hashlib.sha256(key.encode()).digest()[:16])}"


def _argument_error_message(exc: ValidationError) -> str:
    details = []
    errors = exc.errors(include_input=False, include_context=False, include_url=False)
    for item in errors[:5]:
        path = ".".join(map(str, item["loc"])) or "参数"
        # Pydantic 的判别联合错误会把实际传入的标签写进 msg。
        reason = "无效的类型标签" if item["type"] == "union_tag_invalid" else item["msg"]
        details.append(f"{path}: {reason}")
    if len(errors) > 5:
        details.append(f"另有 {len(errors) - 5} 处错误")
    message = "工具参数不正确：" + "；".join(details)
    return message if len(message) <= 512 else message[:511] + "…"


async def invoke(self, node_id, invocation):
    key = f"{invocation.dlv_id}:{invocation.tool_call_id}"
    with call_timing(self.ctx):
        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
            return await self._invoke_locked(node_id, invocation, key)


async def _invoke_locked(self, node_id, invocation, key):
    from . import DIRECTOR_ONLY, CHAT_TOOLS
    ctx = self.ctx
    delivery = ctx.store.deliveries.require(invocation.dlv_id)
    if delivery.node_id != node_id or delivery.status != "submitted" or superseded(ctx, delivery.trace_id):
        error = AgentError("forbidden", "派送已结束或不属于这个会话")
        audit(ctx, delivery, node_id, invocation, error=error.error.message, failure=error.error)
        raise error
    node = ctx.store.nodes.require(node_id)
    fingerprint = hashlib.sha256(json.dumps({"name": invocation.name,
        "arguments": invocation.arguments}, sort_keys=True).encode()).hexdigest()
    saved = None
    try:
        saved = ctx.store.tool_result(key, fingerprint)
        if saved is not None:
            result = replay(ctx, node, delivery, invocation, saved)
            await send_notice(self, invocation, result, delivery)
            return result
        if invocation.name not in TOOL_MODELS:
            raise AgentError("not_found", "没有这个工具")
        if (node.kind == "chat" and invocation.name not in CHAT_TOOLS
                or invocation.name in DIRECTOR_ONLY and node.kind != "director"):
            raise AgentError("forbidden", "这个节点不能使用该工具")
        args_model, result_model = TOOL_MODELS[invocation.name]
        args = args_model.model_validate(invocation.arguments)
    except ValidationError as exc:
        error = AgentError("invalid_request", _argument_error_message(exc))
        fail(ctx, node, delivery, invocation, key, fingerprint, error)
        raise error from exc
    except AgentError as exc:
        if exc.error.code == "duplicate" or saved is not None:
            audit_error(ctx, delivery, node_id, invocation, exc.error, repeated=saved is not None)
        else:
            fail(ctx, node, delivery, invocation, key, fingerprint, exc)
        raise
    if invocation.name == "archive.search":
        return await execute(self, node, delivery, invocation, args, result_model, key, fingerprint, None)
    ids = {prefix + "_id": self.effect_id(key, prefix) for prefix in ("snd", "cap", "ask", "tsk", "dlv")}
    if invocation.name in ("task.update", "task.close"):
        ids["tsk_id"] = args.tsk_id
    if invocation.name == "ask.answer":
        ids["ask_id"] = ctx.gate.resolve_ask_id(args.ask_id)
    if invocation.name == "archive.write" and args.data.get("id"):
        ids["archive_id"] = args.data["id"]
    try:
        with ctx.store.transaction():
            if invocation.name not in READ_TOOLS and not reserve_effect(ctx, delivery.trace_id):
                raise AgentError("forbidden", REPLACED_REASON)
            record = begin_intent(ctx, key, fingerprint, invocation, ids)
    except AgentError as exc:
        audit_error(ctx, delivery, node_id, invocation, exc.error)
        raise
    result = await execute(self, node, delivery, invocation, args, result_model, key, fingerprint, record)
    await send_notice(self, invocation, result, delivery)
    return result


def recheck_search(ctx, node, delivery, invocation, result):
    if invocation.name != "archive.search":
        return
    delivery = ctx.store.deliveries.require(delivery.id)
    node = ctx.store.nodes.require(node.id)
    if delivery.node_id != node.id or delivery.status != "submitted" or superseded(ctx, delivery.trace_id):
        raise AgentError("forbidden", "派送已结束或不属于这个会话")
    args = ArchiveSearchArgs.model_validate(invocation.arguments)
    return ctx.archive.check_search_result(args, node.id, result, delivery=delivery)


def replay(ctx, node, delivery, invocation, saved):
    if "__error__" in saved:
        error = saved["__error__"]
        raise AgentError(error["code"], error["message"], error["retryable"])
    with ctx.store.transaction():
        if invocation.name == "archive.search":
            saved = recheck_search(ctx, node, delivery, invocation, saved)
        elif invocation.name == "archive.read":
            item = saved["item"]
            if item["kind"] in PROJECTION_KINDS:
                current = read_projection(ctx, node, delivery, item["id"])
                if not current or current.model_dump(mode="json") != saved:
                    raise AgentError("forbidden", "本轮的判断方式目录已更新")
            elif item["kind"] == PLACE_SUMMARY:
                current = place_summary(ctx, node, delivery, item["id"])
                if not current or current.model_dump(mode="json") != saved:
                    raise AgentError("forbidden", "当前群聊摘要已变更，请重新读取")
            else:
                saved = ctx.archive.refresh_read_result(node.id, saved, delivery=delivery)
        remember_result(ctx, node, delivery, invocation.name, saved)
        audit(ctx, delivery, node.id, invocation, result=saved, repeated=True)
    return saved


def finish(ctx, node, delivery, invocation, key, fingerprint, result_model, result):
    result = result_model.model_validate(result).model_dump(mode="json")
    with ctx.store.transaction():
        if invocation.name == "archive.search":
            begin_intent(ctx, key, fingerprint, invocation, {})
            result = recheck_search(ctx, node, delivery, invocation, result)
        remember_result(ctx, node, delivery, invocation.name, result)
        ctx.store.save_tool_result(key, fingerprint, result)
        audit(ctx, delivery, node.id, invocation, result=result)
    return result


def audit_error(ctx, delivery, node_id, invocation, failure, *, repeated=False):
    # 结果还没确认时保留核对中的说明，不把它写成“未执行”。
    return audit(ctx, delivery, node_id, invocation, error=failure.message, failure=failure,
                 recovery=recovery_summary(failure.message), repeated=repeated)


def fail(ctx, node, delivery, invocation, key, fingerprint, error):
    terminal = False
    if invocation.name == "capability.call":
        call = ctx.store.cap_calls.get(effect_id(key, "cap"))
        terminal = bool(call and call.status in ("failed", "denied"))
    with ctx.store.transaction():
        if not error.error.retryable or terminal:
            ctx.store.save_tool_result(key, fingerprint, {"__error__": error.error.model_dump()})
        audit_error(ctx, delivery, node.id, invocation, error.error)


async def execute(self, node, delivery, invocation, args, result_model, key, fingerprint, record):
    ctx = self.ctx
    local = invocation.name in LOCAL_TOOLS
    try:
        if invocation.name == "ask.answer":
            if delivery.expect == "note" or not _is_all_owner_delivery(ctx, delivery, allow_group_owner_messages=True):
                raise AgentError("forbidden", "只有本人的答复能改变请示")
            pinned_id = record["effects"].get("ask_id") or args.ask_id
            args = args.model_copy(update={"ask_id": pinned_id})
        if invocation.name == "archive.search":
            result = await self.dispatch(node, delivery, invocation.name, args, key)
            return finish(ctx, node, delivery, invocation, key, fingerprint, result_model, result)
        result = await recover(self, key, record, delivery)
        if result is not None:
            return finish(ctx, node, delivery, invocation, key, fingerprint, result_model, result)
        if local:
            # 这些入口只操作本地数据，效果、工具结果和流水账一次提交。
            with ctx.store.transaction():
                result = await self.dispatch(node, delivery, invocation.name, args, key)
                return finish(ctx, node, delivery, invocation, key, fingerprint, result_model, result)
        result = await self.dispatch(node, delivery, invocation.name, args, key)
        recovered = await recover(self, key, record, delivery, fresh=True)
        return finish(ctx, node, delivery, invocation, key, fingerprint,
                      result_model, recovered if recovered is not None else result)
    except ValidationError as exc:
        error = AgentError("invalid_request", "工具参数或返回值不正确")
        fail(ctx, node, delivery, invocation, key, fingerprint, error)
        raise error from exc
    except AgentError as exc:
        if exc.error.code == "duplicate" and invocation.name == "archive.search":
            audit_error(ctx, delivery, node.id, invocation, exc.error)
            raise
        if invocation.name in ("outbox.send", "capability.call"):
            try:
                restored = await recover(self, key, record, delivery)
                if restored is not None:
                    return finish(ctx, node, delivery, invocation, key, fingerprint, result_model, restored)
            except AgentError as queried:
                exc = queried
        fail(ctx, node, delivery, invocation, key, fingerprint, exc)
        raise exc
    except Exception as exc:
        if not local:
            # 效果可能已经提交，先让下一次按持久对象查询，不缓存不明错误。
            error = AgentError("unavailable", "工具执行暂未取得结果，请稍后重放", True)
        else:
            error = AgentError("internal", "本地工具执行失败，修改已回滚")
        fail(ctx, node, delivery, invocation, key, fingerprint, error)
        raise error from exc
