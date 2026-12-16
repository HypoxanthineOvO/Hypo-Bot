import pytest
from hypo_agent.schema import *
from hypo_agent.tools import DIRECTOR_ONLY, CHAT_TOOLS

SAMPLES = {
    "archive.search": {"query": "进展"}, "archive.read": {"id": "obj_test"},
    "archive.write": {"kind": "object", "data": {}, "source_refs": ["evt_test"]},
    "capability.list": {}, "capability.call": {"capability_id": "project.sessions.recent"},
    "outbox.send": {"target": {"place": "console:owner"}, "content": []},
    "commentary.say": {"text": "正在为你核对状态", "stage": "start"},
    "ask.owner": {"question": "是否继续", "context": {"who": "测试", "where": "测试场所",
        "quote": "测试原话", "guess": "等待确认"}, "options": ["同意", "拒绝"]},
    "task.open": {"title": "测试任务", "brief": "登记任务"},
    "task.update": {"tsk_id": "tsk_test", "status": "done"},
    "task.close": {"tsk_id": "tsk_test"}, "route.handoff": {"reason": "请主任处理"},
    "worker.spawn": {"title": "任务", "brief": "测试", "executor": {"kind": "local_session"}},
    "worker.inject": {"tsk_id": "tsk_test", "message": "补充信息"},
    "node.propose": {"kind": "node", "draft": {"name": "节点"}, "reason": "登记"},
    "people.propose": {"draft": {"name": "同事"}, "reason": "登记"},
    "ask.answer": {"ask_id": "ask_test", "choice": "同意"},
    "owner.delegation": {"action": "get"},
    "grant.standing": {"action": "list"},
    "context.messages": {"place_key": "console:owner"}, "context.notices": {}, "task.list": {},
    "issue.create": {"title": "测试问题", "description": "测试描述"},
    "issue.update": {"issue_id": "iss_0001", "note": "测试进展"},
    "issue.close": {"issue_id": "iss_0001", "resolution": "已验证"}, "issue.list": {},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["director", "manager", "chat"])
@pytest.mark.parametrize("name", list(TOOL_MODELS))
async def test_permission_matrix(ctx, monkeypatch, kind, name):
    node = NodeCard(id=new_id("nd"), name="测试节点", kind=kind, scope="权限测试")
    ctx.store.nodes.put(node)
    delivery = Delivery(id=new_id("dlv"), trace_id=new_id("bat"), node_id=node.id,
                        events=[], expect="reply", status="submitted")
    if name == "ask.answer":
        delivery.events = [Event(id=new_id("evt"), kind="message", dedup_key="console:permission-test",
            channel_id="console", bat_id=delivery.trace_id, sender=Sender(account="console-owner", display_name="本人"),
            occurred_at=ctx.now(), received_at=ctx.now())]
    ctx.store.deliveries.put(delivery)
    called = []
    async def dispatch(*args):
        called.append(True)
        raise AgentError("unavailable", "已通过权限检查")
    monkeypatch.setattr(ctx.tools, "dispatch", dispatch)
    allowed = not (kind == "chat" and name not in CHAT_TOOLS
                   or name in DIRECTOR_ONLY and kind != "director")
    with pytest.raises(AgentError) as error:
        await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id,
            tool_call_id=name, name=name, arguments=SAMPLES[name]))
    assert bool(called) == allowed
    assert error.value.error.code == ("unavailable" if allowed else "forbidden")


@pytest.mark.asyncio
async def test_identity_fields_cannot_be_supplied_as_arguments(ctx, active_delivery):
    node, delivery = active_delivery
    with pytest.raises(AgentError) as error:
        await ctx.tools.invoke(node.id, ToolInvocation(dlv_id=delivery.id, tool_call_id="spoof",
            name="outbox.send", arguments={**SAMPLES["outbox.send"], "from_node": "nd_other"}))
    assert error.value.error.code == "invalid_request"


@pytest.mark.parametrize("name, arguments, expected", [
    ("worker.spawn", {**SAMPLES["worker.spawn"], "executor": "private-value"},
     ["executor:", "dictionary"]),
    ("worker.spawn", {**SAMPLES["worker.spawn"], "executor": {"kind": "private-value"}},
     ["executor.kind:", "Input should be"]),
    ("route.handoff", {"destination": "private-value"},
     ["reason: Field required", "destination: Extra inputs are not permitted"]),
    ("outbox.send", {**SAMPLES["outbox.send"], "content": [
        {"type": "sticker", "source": {"kind": "private-value"}}]},
     ["content.0.source: 无效的类型标签"]),
    ("route.handoff", {"reason": "private-value", "x" * 600: "private-value"}, ["…"]),
])
async def test_argument_errors_explain_fields_without_values(ctx, active_delivery, name, arguments, expected):
    node, delivery = active_delivery
    invocation = ToolInvocation(dlv_id=delivery.id, tool_call_id="invalid", name=name, arguments=arguments)
    for _ in range(2):  # 同一调用重放时也应返回已脱敏的错误
        with pytest.raises(AgentError) as error:
            await ctx.tools.invoke(node.id, invocation)
        failure = error.value.error
        assert failure.code == "invalid_request"
        assert failure.message.startswith("工具参数不正确")
        assert all(part in failure.message for part in expected)
        assert "private-value" not in failure.message
        assert len(failure.message) <= 512
